// Licensed to the .NET Foundation under one or more agreements.
// The .NET Foundation licenses this file to you under the MIT license.
// See the LICENSE file in the project root for more information.

using System;
using System.Threading;
using System.Threading.Tasks;
using BenchmarkDotNet.Attributes;
using MicroBenchmarks;

namespace Microsoft.Extensions.Caching.Memory.Tests
{
    // Several threads work on one cache at a time, so the size accounting behind a size limit is exercised
    // from all of them at once. Except for the near-capacity case the limit is far above anything the
    // benchmark can fill, so a size limited cache must admit every entry it is given and no eviction can be
    // legitimate. The near-capacity case is the other side of it: the limit is below the key space, so once
    // the cache is full every insert of a key that is not there has to be refused and free space, and the
    // cost of that is what it measures.
    //
    // The workers are created in the iteration setup and held at a barrier, so the timed region is the work
    // itself and not thread creation, which would put scheduler startup cost inside every measurement.
    [BenchmarkCategory(Categories.Libraries, Categories.NoWASM)]
    public class MemoryCacheSizeLimitContentionTests
    {
        private const int OperationsPerThread = 20_000;
        private const int KeyCount = 1024;

        private static readonly MemoryCacheEntryOptions s_options = new MemoryCacheEntryOptions { Size = 1 };

        private MemoryCache _cache;
        private Barrier _barrier;
        private Task[] _workers;

        [Params(1, 2, 4, 8, 16)]
        public int ThreadCount { get; set; }

        [IterationSetup(Target = nameof(Set_WithSizeLimit))]
        public void SetupSet() => CreateWorkers(static (cache, threadId) =>
        {
            for (int i = 0; i < OperationsPerThread; i++)
            {
                cache.Set((threadId * OperationsPerThread) + i, i, s_options);
            }
        });

        [IterationSetup(Target = nameof(SetAndGet_WithSizeLimit))]
        public void SetupSetAndGet() => CreateWorkers(static (cache, threadId) =>
        {
            int key = threadId * 97;
            for (int i = 0; i < OperationsPerThread; i++)
            {
                key = (key + 1) & (KeyCount - 1);
                cache.Set(key, i, s_options);
                cache.TryGetValue(key, out _);
            }
        });

        [IterationSetup(Target = nameof(SetSameKey_WithSizeLimit))]
        public void SetupSetSameKey() => CreateWorkers(static (cache, threadId) =>
        {
            for (int i = 0; i < OperationsPerThread; i++)
            {
                cache.Set("shared", i, s_options);
            }
        });

        [IterationSetup(Target = nameof(SetAndRemove_WithSizeLimit))]
        public void SetupSetAndRemove() => CreateWorkers(static (cache, threadId) =>
        {
            int key = threadId * 97;
            for (int i = 0; i < OperationsPerThread; i++)
            {
                key = (key + 1) & (KeyCount - 1);
                cache.Set(key, i, s_options);
                cache.Remove(key);
            }
        });

        // Room for half the keys, so at steady state half of the distinct-key inserts do not fit.
        [IterationSetup(Target = nameof(SetNearCapacity_WithSizeLimit))]
        public void SetupSetNearCapacity() => CreateWorkers(
            static (cache, threadId) =>
            {
                int key = threadId * 97;
                for (int i = 0; i < OperationsPerThread; i++)
                {
                    key = (key + 1) & (KeyCount - 1);
                    cache.Set(key, i, s_options);
                }
            },
            sizeLimit: KeyCount / 2);

        [IterationCleanup]
        public void Cleanup()
        {
            _barrier.Dispose();
            _cache.Dispose();
        }

        [Benchmark]
        public void Set_WithSizeLimit() => Run();

        [Benchmark]
        public void SetAndGet_WithSizeLimit() => Run();

        [Benchmark]
        public void SetSameKey_WithSizeLimit() => Run();

        [Benchmark]
        public void SetAndRemove_WithSizeLimit() => Run();

        [Benchmark]
        public void SetNearCapacity_WithSizeLimit() => Run();

        private void CreateWorkers(Action<MemoryCache, int> work, long sizeLimit = long.MaxValue / 2)
        {
            _cache = new MemoryCache(new MemoryCacheOptions { SizeLimit = sizeLimit });
            _barrier = new Barrier(ThreadCount + 1);
            _workers = new Task[ThreadCount];
            for (int t = 0; t < ThreadCount; t++)
            {
                int threadId = t;
                _workers[t] = Task.Factory.StartNew(
                    () =>
                    {
                        _barrier.SignalAndWait();
                        work(_cache, threadId);
                    },
                    CancellationToken.None,
                    TaskCreationOptions.LongRunning,
                    TaskScheduler.Default);
            }
        }

        private void Run()
        {
            _barrier.SignalAndWait();
            Task.WaitAll(_workers);
        }
    }
}
