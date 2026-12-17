# Buildbarn Architecture Decision Record #13: Local Blob Storage

Author: Fredrik Medley<br/>
Date: 2026-12-17

# Context

The Buildbarn project and its surroundings have evolved since the current implementation of Local Blob Access [ADR #5](0005-local-blob-access-persistency.md):

- Content Defined Chunking (CDC) has been implemented, blobs are passed as whole byte slices instead of streamed.
- With smaller blobs, more entries are stored in the Key Location Map (KLM) leading to increased memory load.
- [Swiss Table](https://abseil.io/blog/20180927-swisstables) has become standard in multiple programming languages.
- Bonanza has been able to removed the need of blocks.

Some missing features include:

- Active synchronization of a storage mirror.

Let's work towards a storange that can benefit of the community improvements and solve more wanted features.

# Single circular buffer

Without a streaming interface, reads from and writes to LocalBlobAccess will finish in a timely manner. Consider the data address to be an inifinite counter which wraps around at the end of the block device.

- Data is valid if `nextWriteOffset - blockDeviceSizeBytes <= location < nextWriteOffset`.
- The physical location is `location % blockDeviceSizeBytes`.

When writing data, an atomic increment of `nextWriteOffset` will give the location of the new blob. Bonanza also holds a reference to the current partially written sector to only performs full sector writes in `pkg/storage/object/local/block_device_backed_location_blob_map.go`.

# Refreshing blobs

Currently, Buildbarn uses "new", "current" and "old" blocks when storing data. These blocks were mostly required to facilitate long streaming writes and reads. With more than one "new" block, refresh bursts, e.g. of a large SDK, will eventually be spread out.

[Bonanza StoreConfiguration](pkg/proto/configuration/storage/object/local/local.proto) also partitions the block device into `new`, `current` and `old` but without the block partitioning. Blobs are always written to the `nextWriteOffset`. Refresh never happens for blobs in the "new" region, always in the "old" regions and with a probability in the current region. The probabilistic approach means that refresh bursts will be spread out, see `getObjectLocation` in `pkg/storage/object/local/store.go`.

# Key Location Map (KLM)

To address blobs, a lossy hash map is used. Lossiness means that entries are dropped when space is needed for new entries.

Let's define

```go
// Offset is the ring buffer position of the blob, to be wrapped at the storage size.
type Offset = uint64;

type BlobAccessLocationMap[TKey, TValue] interface {
	Get(key TKey, expiredLocation Offset) (Offset, error)
	Put(location Offset, expiredLocation Offset) error
}

// KeyHasher is used by the hash map to determine at which index a
// given record needs to be stored. This callback function needs to
// return a 64-bit hash value.
type KeyHasher[TKey comparable] func(key TKey) uint64

// KeyReader reads the key at the given location.
type KeyReader[TKey comparable] func(location Offset) TKey
```

## Swiss Table example

This section describes an implementation with 6 slots per group. Later, the document describe why certain number of bits were chosen and review the possibility for 4 up to 9 slots per group.

Similar to Swiss Table, an `uint64` hash of the full key is split into 36 bits `h1`, 10 bits `h2` bits and 18 bits `h3`. The `h1` values are used to determine the first bucket to probe. Each bucket holds a "group" of 6 hashed keys in the first 64 bits followed by 56 bytes locations and other data. The groups are stored with 64 bytes alignment, which means that each group covers an exact cache line in (most) processors.

Each entry in a group is checked for correct `h2` key. Checking if none of the 6 `h2` in a group are matching is a matter of 64-bit operations using multiplication with `0x0004010040100401`, xor and comparison. Only if one of the 6 entries actually have a match the slow path is taken to check the entries one by one, but the probability for that is $1 - (1023/1024)^6 \approx 0.0059$.

When an entry doesn't fit in a group, a triangular probing sequence is used to find the next group, i.e. `bucket, bucket + 1, bucket + 1 + 2, bucket + 1 + 2 + 3, ...`. This probing sequence will visit all buckets if the size is a power of two and can be made so for other sizes as well, see [GoLang's map](https://cs.opensource.google/go/go/+/refs/tags/go1.27.4:src/internal/runtime/maps/table.go) and [Wikipedia](https://en.wikipedia.org/wiki/Quadratic_probing).

For the lossiness behaviour, entries in each group are sorted by location on insertion, which means that the oldest entry will be displaced.

## KLM location wrap around

A single 64 bytes cache line can store 8 entries with 63 bits/entry and 1 spare byte. Consider
```go
// LossyMapEntry keeps the necessary data to find the value.
type LossyMapEntry struct {
	// h2 is the small bucket collision mitigation hash.
	h2 uint10
	// h3 is another hash comparison in the slow path.
	h3 uint18
	// attempt is the probe sequence length counter, which indicates which bucket
	// to use when there are collissions. The entry is invalid if set to zero.
	attempt uint6
	// location is the lower bits of the location, see LossyMapGroup.highLocation.
	location uint50
}

// LossyMapGroup stores the fictive LossyMapEntry elements inline.
type LossyMapGroup struct {
	h2 [6]uint10
	h3 [6]uint18
	lowLocation [6]uint50
	highLocation uint8
	attempt [6]uint6
}
```

The 50 bits location can address 1 PiB disks. In case of larger block devices, either
* sharding can be applied in front of the block deview storage or
* the location can specify the high bits of the disk location, i.e. blobs are aligned to $2^{n-50}$ boundaries.

By combining `highLocation` and `lowLocation`, it is possible to determain if an entry has been evicted or not. Also note that entries are sorted by location, so `highLocation` is used for the first few slots until `lowLocation` wraps around and `highLocation-1` is used.

## KLM fill rate

[Western Digital](https://documents.westerndigital.com/content/dam/doc-library/en_us/assets/public/western-digital/product/internal-drives/wd-gold-ssd/product-brief-wd-gold-enterprise-class-nvme-ssd.pdf) advertises that their Gold enterprise NVME disks has an UBER rate of 1 in 10^17, i.e. about once per 11 PiB of read data so will serve as a decent standard.

In the current KLM, the chance of finding the object within $k$ iterations at fill rate $r$ is $1-r^k$. The suggested KLM has the change $1-r^{6k}$. Given an average blob size, the number of iterations becomes:

```
Number of iterations for UBER rate of 1 in 10^17.
Average blob size   128 kiB      64 kiB
Fill rate           Old KLM     New KLM
50%                      37           7
75%                      88          16
85%                     156          27
90%                     492          42
```

For each group that is being looked up, the probability of needing a deeper lookup of the full key is $1 - (1023/1024)^6 = 0.0058$ which with 20 iterations is still just $20 \times 0.0058 = 0.12$ times on average for the worst case of a missing entry.

A fill rate of 85% would still be covered by 27 iterations in worst case. With just 64 bytes per 6 KLM entries in memory, a block device of 10 TB will decrease the memory footprint from `10TiB / 64kiB * 66B / 0.5 = 21 GiB`, or `10TiB / 128kiB * 66B / 0.5 = 10 GiB` without content defined chunking (CDC), to `10TiB / 64kiB * 64B / 6 / 0.85 = 2.0 GiB`, a factor of 10.

## Clearing entries

When writing an entry, the other entries are verified to not have been evicted. If evicted, their `attempt` value is set to zero.

If very unlucky, a `LossyMapGroup` might not have been updated until `highLocation` has wrapped around. In that case, an entry is believed to be freesh until accessed and found to have a non-matching key. Apart from some extra latency when reading "corrupted" data, the entry in the group will use up a slot until read or evicted.

The probability of a single group to be missed, out of $k$ groups, in $n$ writes is $\left(1 - \frac{1}{k}\right)^n \approx e^{-n/k}$. Let $X_i$ be 1 if group $i$ is chosen and 0 otherwise. Then the number of missed groups $X = \sum_i X_i$ which gives:

$$E[X] = k\left(1 - \frac{1}{k}\right)^n \approx k e^{-n/k}$$

How correlated are $X_i$ and $X_j$? If both $i$ and $j$ are missed, only $k-2$ groups have been chosen from and $X_i$ and $X_j$ are nearly independent:

$$\frac{P(I_j = 1 | I_i = 1)}{P(I_i = 1)\,P(I_j = 1)}
= \frac{\left(\frac{k-2}{k}\right)^n}{\left(\frac{k-1}{k}\right)^{2n}}
= \left(\frac{k\left(k-2\right)}{\left(k-1\right)^2}\right)^n
= \left(\frac{\left(k-1\right)^2-1}{\left(k-1\right)^2}\right)^n
= \left(1 - \frac{1}{(k - 1)^2}\right)^n
\approx e^{-\frac{n}{k^2}}$$

Assume 64 kiB average blob size, 0.85% fill rate and 6 slots per group, then 1 TiB disk and $2^3-1=7$ rewrites gives:

$$k = 1 \mathrm{TiB} / 64 \mathrm{kiB} / 0.85 / 6 \approx 3289650$$
$$n = 1 \mathrm{TiB} / 64 \mathrm{kiB} \times 7 = 117440512$$
$$\frac{P(I_j = 1 | I_i = 1)}{P(I_i = 1)\,P(I_j = 1)} \approx e^{-\frac{n}{k^2}} \approx 0.9999891$$

If numbers show that $X_i\mathrm{s}$ are "nearly independent", Poisson approximation $\lambda = E[X] = ke^{-\frac{n}{k}} \approx 1.03 \times 10^{-9}$ gives:

$$P(X \ge 1)
= 1 - P(X = 0) \approx 1 - e^{-\lambda}
= 1 - e^{-k e^{-n/k}}
\approx k e^{-n/k}
\approx 1.03 \times 10^{-9}
$$

As a side note, this problem statement is very much related to the [Coupon Collector's Problem](https://en.wikipedia.org/wiki/Coupon_collector%27s_problem) describes the probability that more than $t$ boxes need to be picked to have collected all the $n$ coupons available in the serial boxes.

# Deciding design numbers

## Fill rate

Denote the number of slots per group $g$ and the map fill rate $r$. The probability of an occupied slot after $k$ probing iterations is:

$$p = r^{gk}$$

The probability of disk bit flip on a chunk of size $s$ bytes is $s \times 8 \times 10^{-17}$. Let's aim for the same probability of disk bit flip as only finding slots occupied by other blobs. An average blob size of $s=64\mathrm{kiB}$ then gives:

$$r^{gk} = 8s\times10^{-17} \Leftrightarrow
gk\ln\left(r\right) = \ln\left(8s\times10^{-17}\right) \Leftrightarrow
k = \frac{\ln\left(8s\times10^{-17}\right)}{g\ln\left(r\right)}$$

In the table below, a fill rate of 85% gives a dense map but still limited number of probing iterations.
```
Slots per 64B    50%    75%    85%    90%
            1     38     91    160    247
            2     19     46     80    124
            3     13     31     54     83
            4     10     23     40     62
            5      8     19     32     50
            6      7     16     27     42
            7      6     13     23     36
            8      5     12     20     31
            9      5     11     18     28
```

## Evicting entries

It turns out that the probability of not evicting entries is plummeting when increasing the range of `highLocation`. See the table in the next section.

## Slots per group

With less `h2` bits, the slow path of checking every slot in the group will be taken more frequently. That only affects CPU time, not memory usage.

With less `h2` and `h3` bits, the probability of having to read the full key from disk increase. Reading from disk introduce both latency and usage of disk cache. Reading just a small key but taking up a single 4 kiB disk cache page is waste of memory, what was intended to be saved in the first place.

The table below shows different disk sizes, the requirement on `lowLocation`, different number of slots per group and assumes that the full disk is rewritten every 24 hours. The evaluation criteria is the probability of missed eviction per written bit, number slow slot evaluations per second and how many times the key has to be read from disk, triggering one 4 kiB page cache entry to be occupied per read. 

```
diskSize groups  klmSize h2Bits h3Bits highLocBits lowLocBits notEvicted/bit getSlowPath/s keyVerify/s pageCache/min
   1 PiB      4  301 GiB     16     48           4         50        2.7e-30          1269           0           0 B
   1 PiB      4  301 GiB     16     48           8         50              0          1269           0           0 B
   1 PiB      5  240 GiB     12     34           2         50        4.3e-13         21805           0           0 B
   1 PiB      5  240 GiB     12     33           7         50       1.4e-243         21805           0           0 B
   1 PiB      6  200 GiB     10     19           2         50        2.8e-14         93300           0        20 kiB
   1 PiB      6  200 GiB     10     18           8         50              0         93300           0        41 kiB
   1 PiB      7  172 GiB      9      7           8         50              0        198893         707       165 MiB
   1 PiB      7  172 GiB      9      6          15         50              0        198893        1415       331 MiB
   1 PiB      8  150 GiB      7      0           8         50              0        831123      362470        82 GiB
   1 PiB      8  150 GiB      6      0          16         50              0       1617678      724941       165 GiB
  32 TiB      4    9 GiB     16     48           4         45        2.7e-30            39           0           0 B
  32 TiB      4    9 GiB     16     48           8         45              0            39           0           0 B
  32 TiB      5    7 GiB     12     39           2         45        4.3e-13           681           0           0 B
  32 TiB      5    7 GiB     12     38           7         45       1.4e-243           681           0           0 B
  32 TiB      6    6 GiB     10     24           2         45        2.8e-14          2915           0          20 B
  32 TiB      6    6 GiB     10     23           8         45              0          2915           0          41 B
  32 TiB      7    5 GiB      9     12           8         45              0          6215           0       165 kiB
  32 TiB      7    5 GiB      9     11          15         45              0          6215           1       331 kiB
  32 TiB      8    4 GiB      8      4           8         45              0         13164         353        82 MiB
  32 TiB      8    4 GiB      8      3          16         45              0         13164         707       165 MiB
  32 TiB      9    4 GiB      5      0           8         45              0        100495       45308        10 GiB
  32 TiB      9    4 GiB      4      0          17         45              0        178142       90617        20 GiB
   1 TiB      4  301 MiB     16     48           4         40        2.7e-30             1           0           0 B
   1 TiB      4  301 MiB     16     48           8         40              0             1           0           0 B
   1 TiB      5  240 MiB     12     44           2         40        4.3e-13            21           0           0 B
   1 TiB      5  240 MiB     12     43           7         40       1.4e-243            21           0           0 B
   1 TiB      6  200 MiB     10     29           2         40        2.8e-14            91           0           0 B
   1 TiB      6  200 MiB     10     28           8         40              0            91           0           0 B
   1 TiB      7  172 MiB      9     17           8         40              0           194           0         165 B
   1 TiB      7  172 MiB      9     16          15         40              0           194           0         331 B
   1 TiB      8  150 MiB      8      9           8         40              0           411           0        82 kiB
   1 TiB      8  150 MiB      8      8          16         40              0           411           0       165 kiB
   1 TiB      9  133 MiB      7      3           8         40              0           861          44        10 MiB
   1 TiB      9  133 MiB      7      2          17         40              0           861          88        20 MiB
```

Even if 1 TiB disks can be supported with 8 or 9 slots per group, the 1 PiB disk still needs 6 slots per group. Having multiple implementations is not worth the complexity and we miss out on another 25% saving on memory. Having 1 PiB should support most use cases of today without having to apply sharding in front of the storage.

# KLM randomness

To avoid mirrors to potentially get the same hash collisions, a random seed for the `h1+h2+h3` hashing can be choosen on startup and persisted over restarts.

# Deduplicating over instance names

Currently, each KLM entry contains the sha256 of the key. Therefore, the key can be fully verified within the map. The proposed design does not allow that because the final key comparison is performed by reading the key from the block device.

The use case for multiple entries pointing to the same blob, e.g. the same blob is used for multiple instances. The current implementation hashes instance name and blob key together to form the KLM key.

In the suggested design two entries are stored, with a CAS blob as an example:

```
// The blob with empty instance name.
blob_key            = sha256(blob_digest)
blob_value          = blob_key + blob_content

// A blob access marker for a blob with a given instance name.
instance_blob_key   = sha256(instance_name + blob_digest)
instance_blob_value = instance_key
```

A client is only authorised to read the blob if both entries can be found.

# Data corruption

Blobs in the Content Addressable Storage (CAS) can be validated against its digest reference. For the Action Cache (AC), entries are prepended with a checksum. A validator validates on read if the checksum is correct.

When reading via a virtual file system, every read from the application layer may trigger a read from the backing storage which leads to extensive checksum calculations. This is resolved with a simple in memory LRU cache.

Because the KLM is a lossy map, there is no risk of leaving unreferenced entries behind, leaking memory.

# Persistency

To be able to reload data after a restart, the data block device. Apart from the KLM itself, `nextWriteOffset` and `hashSeed` for `h1+h2+h3` needs to be stored. For simplicity of administration, the first 64 bytes of the KLM can be reserved for this metadata.

# Active replication

This active replication is meant to repopulate mirrors withing a storage cluster to maintain up for redundancy. Replication between a central and edge cluster is out of scope for this chapter.

A 1 TB block device with an average of 64 kiB blob size an 85% KLM fill rate will use 200 MiB memory. This makes it feasible to take a snapshot of the KLM.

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

With the same hash stored for multiple instance names and the same instance name stored for multiple hashes, there is a potential for deduplication. One way is to introduce another instance name register which simply use an `uint64` as increasing counter and then store the `uint64` in the blob store. A bit flip in this storage would invalidate all blobs stored for a single instance, much more severe than just loosing a single blob, so some redundancy is preferable for the deduplication table.

Assume 20 character instance name on average, 32 bytes hash and 3 bytes size, then each entry would add 55 B of storage on the block device. Assuming each blob is stored for 10 instance names, that means 550 B extra per blob, or wasting 0.84% of the disk space. The complexity of deduplication seems not worth it for saving less than 1% of the disk space.

Given a blob known to replicate, The destination need to know how to fetch each blob and because this fetching is only for synchronisation, blobs should not be refreshed. Therefore, a special `getBlobWithoutRefresh` is part of `BlobStoreReplication`.

To allow the storage to replicate blobs in order of age, a timestamp of when the blob last was refreshed is beneficial.
