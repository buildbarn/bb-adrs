#!/usr/bin/env python3
from math import ceil, ceil, exp, log2

def sizeStr(x):
    sizes = [
        "B",
        "kiB",
        "MiB",
        "GiB",
        "TiB",
        "PiB",
        "EiB",
    ]
    for i, size in enumerate(sizes):
        if x < 1*1024**(i+1):
            break
    return "%d %s" % (x / 1024**i, size)


# Assume the disk is rewritten every 24h.
diskWriteTime = 24*60*60
# Assume more get than put calls.
getsPerPut = 100
avgBlobSize = 64*1024
attemptBits = 6

fillRates = [0.5, 0.75, 0.85, 0.9]
print("Needed get iterations for fill rates:")
print("groups %s" % " ".join([f"{fillRate*100:5.0f}%" for fillRate in fillRates]))
for groupSize in range(1, 10):
    print("%6d" % groupSize, end="")
    for fillRate in [0.5, 0.75, 0.85, 0.9]:
        maxGetIterations = -log2(1e17/(8*avgBlobSize))/log2(fillRate)/groupSize
        print(" %6.0f" % (ceil(maxGetIterations * 1) / 1), end="")
    print()
print()

fillRate = 0.85
print("%s %s  %s %s %s %s %s %s %s %s %s" % (
    "diskSize",
    "groups",
    "klmSize",
    "h2Bits",
    "h3Bits",
    "highLocBits",
    "lowLocBits",
    "notEvicted/bit",
    "getSlowPath/s",
    "keyVerify/s",
    "pageCache/min",
))
for lowLocationBits in [50, 45, 40]:
    for groupSize in range(4, 10):
        for highLocationIndex in range(2):
            highLocationBits = (8 * 64 - 2) % groupSize + 2 + groupSize * highLocationIndex
            maxGetIterations = -log2(1e17/(8*avgBlobSize))/log2(fillRate)/groupSize
            writes = 2**highLocationBits-1
            diskSize = 2**lowLocationBits

            h23BitsFirstEightBytes = 64 // groupSize
            h23Bits = min(64, (8 * 64 - highLocationBits) // groupSize - lowLocationBits - attemptBits)
            h2Bits = min(h23BitsFirstEightBytes, h23Bits)
            if h2Bits <= 0:
                continue
            h3Bits = h23Bits - h2Bits

            avgSlotsToProcessOnPut = 1 / (1 - fillRate)
            avgGroupsToProcessOnPut = 1 / (1 - fillRate**groupSize)
            avgKeyVerifyOnPut = (avgSlotsToProcessOnPut - 1) / 2**h23Bits

            avgSlotsToProcessOnGet = 1 / (1 - fillRate) / 2
            avgGroupsToProcessOnGet = 1 / (1 - fillRate**groupSize) / 2
            avgKeyVerifyOnGet = (avgSlotsToProcessOnGet - 1) / 2**h23Bits

            avgSlowPathPerGroup = 1 - (1 - 1/2**h2Bits)**groupSize
            avgSlowPathPerGet = avgSlowPathPerGroup * avgGroupsToProcessOnGet

            groupCount = int(ceil(diskSize / avgBlobSize / groupSize / fillRate))
            klmSize = groupCount * 64
            putsPerBit = 1 / (8 * avgBlobSize)
            putsPerMiB = 2**20 / avgBlobSize
            putsPerGiB = 2**30 / avgBlobSize
            # Numbers for rewriting the whole disk writes times.
            multiPutCount = writes * diskSize / avgBlobSize
            avgGroupsMissedEvictionPerPut = groupCount * exp(-multiPutCount/groupCount) / multiPutCount
            putsPerSecond = diskSize / avgBlobSize / diskWriteTime

            pageCacheCostPerSecond = avgKeyVerifyOnGet * getsPerPut * putsPerSecond * 4096
            print("%8s %6d %8s %6d %6d %11d %10d %14s %13d %11d %13s" % (
                sizeStr(diskSize),
                groupSize,
                sizeStr(klmSize),
                h2Bits,
                h3Bits,
                highLocationBits,
                lowLocationBits,
                "%.1e" % (avgGroupsMissedEvictionPerPut * putsPerBit) if avgGroupsMissedEvictionPerPut else "0",
                avgSlowPathPerGet * getsPerPut * putsPerSecond,
                avgKeyVerifyOnGet * getsPerPut * putsPerSecond,
                sizeStr(pageCacheCostPerSecond * 60),
            ))
