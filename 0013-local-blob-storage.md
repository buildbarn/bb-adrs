# Buildbarn Architecture Decision Record #13: Local Blob Storage

Author: Fredrik Medley<br/>
Date: 2026-12-17

# Context

The Buildbarn project and its surroundings have evolved since the current implementation of Local Blob Access [ADR #5](0005-local-blob-access-persistency.md):

- Content Defined Chunking (CDC) has been implemented, blobs are passed as whole byte slices instead of streamed.
- With smaller blobs, more entries are stored in the Key Location Map (KLM) leading to increased memory load.
- [Swiss Table](https://abseil.io/blog/20180927-swisstables) has become standard in multiple programming languages.
- Bonanza has been able to remove the need for blocks.

Some missing features include:

- Active synchronization of a storage mirror.

Let's work towards a storage that can benefit from the community improvements and solve more wanted features.

# Single circular buffer

Without a streaming interface, reads from and writes to LocalBlobAccess will finish in a timely manner. Consider the data address to be an infinite counter which wraps around at the end of the block device.

- Data is valid if `nextWriteOffset - blockDeviceSizeBytes <= location < nextWriteOffset`.
- The physical location is `location % blockDeviceSizeBytes`.

When writing data, an atomic increment of `nextWriteOffset` will give the location of the new blob. Bonanza also holds a reference to the current partially written sector to only perform full sector writes in `pkg/storage/object/local/block_device_backed_location_blob_map.go`.

# Refreshing blobs

Currently, Buildbarn uses "new", "current" and "old" blocks when storing data. These blocks were mostly required to facilitate long streaming writes and reads. With more than one "new" block, refresh bursts, e.g. of a large SDK, will eventually be spread out.

[Bonanza StoreConfiguration](pkg/proto/configuration/storage/object/local/local.proto) also partitions the block device into `new`, `current` and `old` but without the block partitioning. Blobs are always written to the `nextWriteOffset`. Refresh never happens for blobs in the "new" region, always in the "old" regions and with a probability in the current region. The probabilistic approach means that refresh bursts will be spread out, see `getObjectLocation` in `pkg/storage/object/local/store.go`.

# Bit error probability

[Western Digital](https://webobjects2.cdw.com/is/content/CDW/cdw/on-domain-cdw/brands/western-digital/brochure-western-digital-data-center-family-121124.pdf) advertises that their Gold enterprise NVME disks has an UBER rate of 1 in 10^17, i.e. about once per 11 PiB of read data so will serve as a decent standard. With an average blob size of $\overline{\lvert blob \rvert}=64\mathrm{kiB}=2^{19}\mathrm{bits}$, the probability of reading a bad blob is:

$$p_{uber}=\overline{\lvert blob \rvert}\times10^{-17}=2^{19}\times10^{-17} \approx 5.2\times10^{-12}$$

This probability will be used when choosing design parameters below.

# Key Location Map (KLM)

To find the location of the stored blobs, a lossy hash map is used. Lossiness means that entries are dropped when space is needed for new entries.

Let's define

```go
// Offset is the ring buffer position of the blob, to be wrapped at
// the storage size.
type Offset = uint64;

type Key = uint64;

type BlobAccessLocationMap interface {
	Get(key Key, expiredLocation Offset) (Offset, error)
	Put(key Key, location Offset, expiredLocation Offset) error
}
```

One important design parameter is to only access the disk when reading and writing blobs. Unless the whole key for an entry is stored in memory, existence checking will have to read the remainder of the key from disk. Even a small read will both add latency and consume a 4 kiB disk cache page leading to memory not saved in the end.

## Swiss Table

This section describes an implementation with 7 slots per group for 1 PiB storage. Later, the document describes why a certain number of bits were chosen and reviews the possibility for 4 up to 9 slots per group and how different storage sizes can be accommodated.

Similar to Swiss Table, an `uint64` hash of the full key is split into 32 bits `h1`, 9 bits `h2` bits and 7 bits `h3`. The `h1` values are used to determine the first bucket to probe. Each bucket holds a "group" of 7 hashed keys in the first 64 bits followed by 56 byte locations and other data. The groups are stored with 64 bytes alignment, which means that each group covers an exact cache line in (most) processors.

Each entry in a group is checked for the correct `h2` key. Checking if none of the 7 `h2` in a group are matching is a matter of 64-bit operations using multiplication with `0x0040201008040201`, xor and comparison. Only if one of the 7 entries actually have a match the slow path is taken to check the entries one by one, but the probability for the slow path is $1 - (511/512)^7 \approx 0.014$.

## Data structure

A single 64 bytes cache line can store 7 entries as:
```go
// LossyMapGroup stores h2 for SIMD comparison.
// 7*9 + 8 + 7*(7+50+6) = 512 bits.
type LossyMapGroup struct {
	// h2 is the small bucket collision mitigation hash.
	h2 [7]uint9
	highLocation uint8
	slots [7]LossyMapSlot
}

type LossyMapSlot struct {
	// h3 is another hash comparison in the slow path.
	h3 uint7
	// lowLocation is the lower bits of the location, the higher bits are stored in
	// LossyMapGroup.highLocation.
	lowLocation uint50
	// attempt is the probe sequence length counter, which indicates which bucket
	// to use when there are collisions. The entry is invalid if set to zero.
	attempt uint6
}
```

## KLM fill rate

Denote the number of slots per group $g$, $g=1$ in the current implementation, and the map fill rate $r$. The probability of an occupied slot after $k$ probing iterations is:

$$p_{occupied} = r^{gk} \Leftrightarrow
k = \frac{\ln{p_{occupied}}}{g\ln{r}}$$

Let's aim for the probability of only finding occupied slots to be the same as disk bit error on the accessed blob, i.e. $p_{occupied} = p_{uber}$:

```
Needed get iterations given a fill rate.
    Average blob size = 64kiB     Average blob size = 64B
g    50%    75%    85%    90%    50%    75%    85%    90%
1     38     91    160    247     48    115    203    313
2     19     46     80    124     24     58    102    157
3     13     31     54     83     16     39     68    105
4     10     23     40     62     12     29     51     79
5      8     19     32     50     10     23     41     63
6      7     16     27     42      8     20     34     53
7      6     13     23     36      7     17     29     45
8      5     12     20     31      6     15     26     40
9      5     11     18     28      6     13     23     35
```

The table shows that a fill rate of 85% gives a dense map but still a limited number of probing iterations with $g \ge 4$ whereas 50% is more suited for $g=1$, the current implementation. The case of $\overline{\lvert blob \rvert} = 64\mathrm{B}$ shows that $g \ge 4$ also works for extremely small blobs.

## Hash collision probability

Consider a map with $n$ slots where keys are compared using $h$ bits. The keys for the entries are assumed to be randomised, e.g. by using a good hash function. When checking all entries for a match with a given key, the probability of finding the key is $n/{2^{h_{bits}}}$. Hash maps are used to quickly reject some keys, but that doesn't alter the probability on its own. The probe iteration limit sets the maximum on the number of keys to try to $gk < n$.

Let's aim for the same probability for hash collision as for disk error on a blob:

$$p_{uber} = \frac{gk}{2^{h_{bits}}}$$

Given a $key$, the first group to look at is in bucket:

$$h_1 = key \mod \frac{n}{g} \Rightarrow h_{1-bits} = \log_2\frac{n}{g}$$

Let's store $h_{23} = \lfloor\frac{g \times key}{n}\rfloor \mod 2^{h_{23-bits}}$ as the hash inside the slot in `LossyMapGroup`.

With an average blob size of 64 kiB, the disk size $d = \frac{n}{r} \times 64 \times 1024 = \frac{n}{r}\times2^{16}$. The number of bits to address the whole disk is

$$\begin{split}
lowLocation_{bits} &= \lceil\log_2d\rceil \\
&= \lceil \log_2\frac{n}{r} \rceil + 16 \\
&= \lceil \log_2\frac{g}{r} + h_{1-bits} \rceil + 16 \\
&= \lceil \log_2\frac{g}{r} + h_{bits} \rceil + 16 - h_{23-bits} \\
&= \lceil \log_2\frac{g}{r} + \log_2\frac{gk}{p_{uber}} \rceil + 16 - h_{23-bits} \\
&= \lceil \log_2\frac{g}{r} + \log_2\frac{\ln{p_{occupied}}}{p_{uber}\ln{r}} \rceil + 16 - h_{23-bits}
\end{split}$$

With $g=7$, $r=85%$ and $\overline{\lvert blob \rvert}=64\mathrm{kiB}=2^{19}\mathrm{bits}$, the result is

$$lowLocation_{bits} + h_{23-bits} = \lceil \log_2\frac{6}{0.85} + \log_2\frac{\ln{2^{19} \times 10^{-17}}}{2^{19} \times 10^{-17}\ln{0.85}} \rceil + 16 = 64$$

This is handy because the number of bits to store in `LossyMapSlot` becomes independent of block device size. For example:

$$\begin{split}
d=1 PiB &\Rightarrow lowLocation_{bits}=50, h_{1-bits}=32, h_{23-bits}=14 \\
d=32 TiB &\Rightarrow lowLocation_{bits}=45, h_{1-bits}=27, h_{23-bits}=19 \\
d=1 TiB &\Rightarrow lowLocation_{bits}=40, h_{1-bits}=22, h_{23-bits}=24 \\
\end{split}$$

## Probing sequence

When an entry doesn't fit in a group, a triangular probing sequence is used to find the next group, i.e. `bucket, bucket + 1, bucket + 1 + 2, bucket + 1 + 2 + 3, ...`. This probing sequence will visit all buckets if the size is a power of two and can be made so for other sizes as well, see [GoLang's map](https://cs.opensource.google/go/go/+/refs/tags/go1.27.4:src/internal/runtime/maps/table.go) and [Wikipedia](https://en.wikipedia.org/wiki/Quadratic_probing).

## Eviction

For the lossiness behaviour, entries in each group are sorted by location on insertion, which means that the oldest entry will be displaced.

During write or when the slow path of a group is taken during get, all the entries in the group are verified to not have been evicted. If evicted, their `attempt` value is set to zero.

To determine if an entry has been evicted, `highLocation` and `lowLocation` are combined and compared against the current circular buffer range. Note that entries are sorted by location, so `highLocation` is used for the first few slots until `lowLocation` wraps around and `highLocation-1` is used.

If very unlucky, a `LossyMapGroup` might not have been updated until `highLocation` has wrapped around. In that case, an entry is believed to be fresh until accessed and found to have a non-matching key. Apart from some extra latency when reading "corrupted" data, the entry in the group will use up a slot until read or evicted.

The probability of a single group to be missed, out of $k$ groups, in $n$ writes is $\left(1 - \frac{1}{k}\right)^n \approx e^{-n/k}$. Let $X_i$ be 1 if group $i$ is chosen and 0 otherwise. Then the number of missed groups $X = \sum_i X_i$ which gives:

$$E[X] = k\left(1 - \frac{1}{k}\right)^n \approx k e^{-n/k}$$

How correlated are $X_i$ and $X_j$? If both $i$ and $j$ are missed, only $k-2$ groups have been chosen from and $X_i$ and $X_j$ are nearly independent:

$$\frac{P(I_j = 1 \text{ and } I_i = 1)}{P(I_i = 1)\,P(I_j = 1)}
= \frac{\left(\frac{k-2}{k}\right)^n}{\left(\frac{k-1}{k}\right)^{2n}}
= \left(\frac{k\left(k-2\right)}{\left(k-1\right)^2}\right)^n
= \left(\frac{\left(k-1\right)^2-1}{\left(k-1\right)^2}\right)^n
= \left(1 - \frac{1}{(k - 1)^2}\right)^n
\approx e^{-\frac{n}{k^2}}$$

Assume $\overline{\lvert blob \rvert}=64\mathrm{kiB}$, $r=85%$ and $g=7$, then 1 TiB disk and $2^4-1=15$ rewrites gives:

$$k = 1 \mathrm{TiB} / 64 \mathrm{kiB} / 0.85 / 7 \approx 2819700$$
$$n = 1 \mathrm{TiB} / 64 \mathrm{kiB} \times 15 = 251658240$$
$$\frac{P(I_j = 1 \text{ and } I_i = 1)}{P(I_i = 1)\,P(I_j = 1)} \approx e^{-\frac{n}{k^2}} \approx 0.999977$$

If numbers show that $X_i\mathrm{s}$ are "nearly independent", Poisson approximation $\lambda = E[X] = ke^{-\frac{n}{k}} \approx 1.97 \times 10^{-27}$ gives:

$$P(X \ge 1)
= 1 - P(X = 0) \approx 1 - e^{-\lambda}
= 1 - e^{-k e^{-n/k}}
\approx k e^{-n/k}
\approx 1.97 \times 10^{-27}
$$

It turns out that the probability of not evicting entries plummets when increasing the range of `highLocation`, in this example just 4 bits. See the table in the next section.

As a side note, this problem statement is very much related to the [Coupon Collector's Problem](https://en.wikipedia.org/wiki/Coupon_collector%27s_problem) describes the probability that more than $t$ boxes need to be picked to have collected all the $n$ coupons available in the serial boxes.

## Deciding design numbers

With less `h2` bits, the slow path of checking every slot in the group will be taken more frequently. That only affects CPU time, not memory usage.

Given $\overline{\lvert blob \rvert}=64\mathrm{kiB}$, the table below shows different disk sizes, the requirement on `lowLocation` and different number of slots per group. The evaluation criteria is the probability of missed eviction per written bit and the probability of slow slot evaluations.

```
diskSize groupSize klmSize h1Bits h2Bits h3Bits highLocBits lowLocBits slowPath notEvicted/writtenBit
   1 PiB         4 301 GiB   32.2     16     48           4         50     0.0%               2.7e-30
   1 PiB         4 301 GiB   32.2     16     48           8         50     0.0%                     0
   1 PiB         5 240 GiB   31.9     12     34           2         50     0.1%               4.3e-13
   1 PiB         5 240 GiB   31.9     12     33           7         50     0.1%              1.4e-243
   1 PiB         6 200 GiB   31.6     10     19           2         50     0.5%               2.8e-14
   1 PiB         6 200 GiB   31.6     10     18           8         50     0.5%                     0
   1 PiB         7 172 GiB   31.4      9      7           8         50     1.0%                     0
   1 PiB         7 172 GiB   31.4      9      6          15         50     1.0%                     0
   1 PiB         8 150 GiB   31.2      7      0           8         50     4.2%                     0
   1 PiB         8 150 GiB   31.2      6      0          16         50     8.1%                     0

Chosen design point:
   1 PiB         7 172 GiB   31.4      9      7           8         50     1.0%                     0
  32 TiB         7   5 GiB   26.4      9     12           8         45     1.0%                     0
   1 TiB         7 172 MiB   21.4      9     17           8         40     1.0%                     0
```

The requirement of $lowLocation_{bits} + h_{23-bits} \ge 64$ results in the choice of $g=7$. The probability for not evicting entries is also high enough with $highLocation_{bits}=8$.

With just 64 bytes per 7 KLM entries in memory, a block device of 10 TB will decrease the memory footprint from `10TiB / 64kiB * 66B / 0.5 = 21 GiB`, or `10TiB / 128kiB * 66B / 0.5 = 10 GiB` without content defined chunking (CDC), to `10TiB / 64kiB * 64B / 7 / 0.85 = 1.7 GiB`, a factor of 12.

## Key randomness

To avoid mirrors to potentially get the same hash collisions, a random seed for the `h1+h2+h3` hashing can be chosen on startup and persisted over restarts.

# Persistency

To be able to reload data after a restart, the data block device. Apart from the KLM itself, `nextWriteOffset` and `hashSeed` for `h1+h2+h3` need to be stored. For simplicity of administration, the first 16 bytes of the block device can be reserved for this metadata.

## Single block device configuration

To further simplify configuration, the persistency metadata, key location map and the blob content can all be stored in the same block device.

# Deduplicating over instance names

Multiple instances might write the same blob to disk, but all instances should potentially not have access to it. This can be solved by letting each access do two lookups in the KLM:

1. The key is the blob digest without any instance name, the value is the blob content.
2. The key is a tuple `(instance name, blob digest)`, the value is empty.

A client is only authorised to read the blob if both entries can be found.

# Data corruption

Blobs in the Content Addressable Storage (CAS) can be validated against its digest reference. For the Action Cache (AC), entries are prepended with a checksum. A validator validates on read if the checksum is correct.

When reading via a virtual file system, every read from the application layer may trigger a read from the backing storage which leads to extensive checksum calculations. This is resolved with a simple in memory LRU cache.

With a non-lossy map, a bit error on disk could lead to not being able to clean up entries on removal. Because the KLM is a lossy map, there is no risk of leaving unreferenced entries behind and leaking memory.

# Active replication

The active replication design is meant to repopulate mirrors within a single storage cluster to maintain up for redundancy. Replication between a central and edge cluster is out of scope for this section.

A 1 TB block device with an average of 64 kiB blob size and 85% KLM fill rate will use 172 MiB memory. This makes it feasible to take a snapshot of the KLM.

Replication use cases:
* mirrorA is upgraded to new version.
* A mirror was dropped and a replacement has been started.
* One shard has been added.
* One shard has been removed.

In the first two cases, the entries can "simply" be copied over. In the last two cases, all entries in the cluster need to pass through the sharding algorithm to see if they should go to our destination storage or not. Therefore, let the local storage nodes implement an interface for enumerating all blobs of interest:

```protobuf
service BlobStoreReplication {
  rpc listBlobs(storageConfig) stream Key
  rpc getBlobWithoutRefresh(key) bytes
}
```

To be able to calculate sharding, all sharding information needs to be readable from each storage, i.e. a digest. A digest includes instance name, hash function, hash value and a size value. The size is not related to the size of the stored data, rather the size of the key that was hashed.

Assume 20 character instance names on average, 32 bytes hash and 3 bytes size, then each entry would add 55 B of storage on the block device. Assuming each blob is stored for 10 instance names, that means 550 B extra per blob, or wasting 0.84% of the disk space. The complexity of deduplication seems not worth it for saving less than 1% of the disk space.

Given a blob known to replicate, the destination needs to fetch each blob without it being refreshed. Therefore, a special `getBlobWithoutRefresh` is part of `BlobStoreReplication`.

To allow the storage to replicate blobs in order of age, a timestamp of when the blob last was refreshed is beneficial.

## Deduplicating instance names

With the same hash stored for multiple instance names and the same instance name stored for multiple hashes, there is a potential for deduplication. One way is to introduce another instance name register which simply uses an `uint64` as an increasing counter and then stores the `uint64` in the blob store. A bit error in this storage would invalidate all blobs stored for a single instance, much more severe than just losing a single blob, so some redundancy is preferable for the deduplication table.

For a 1 PiB disk, the whole disk content could be lost after $\frac{1}{1024^5 \times 8 \times 10^{-17}} \approx 11$ writes. Assuming the whole disk is rewritten once per day, that means losing all data every 11 days. A 32 TiB disk gives 355 days on average.
