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
    // from all of them at once. The limit is far above anything the benchmark can fill, so a size limited
    // cache must admit every entry it is given and no eviction can be legitimate.
    [BenchmarkCategory(Categories.Libraries, Categories.NoWASM)]
    public class MemoryCacheSizeLimitContentionTests
    {
        private const int OperationsPerThread = 20_000;
        private const int KeyCount = 1024;

        private static readonly MemoryCacheEntryOptions s_options = new MemoryCacheEntryOptions { Size = 1 };

        private MemoryCache _cache;

        [Params(1, 2, 4, 8, 16)]
        public int ThreadCount { get; set; }

        [IterationSetup]
        public void Setup() => _cache = new MemoryCache(new MemoryCacheOptions { SizeLimit = long.MaxValue / 2 });

        [IterationCleanup]
        public void Cleanup() => _cache.Dispose();

        [Benchmark]
        public void Set_WithSizeLimit() => Run(static (cache, threadId) =>
        {
            for (int i = 0; i < OperationsPerThread; i++)
            {
                cache.Set((threadId * OperationsPerThread) + i, i, s_options);
            }
        });

        [Benchmark]
        public void SetAndGet_WithSizeLimit() => Run(static (cache, threadId) =>
        {
            int key = threadId * 97;
            for (int i = 0; i < OperationsPerThread; i++)
            {
                key = (key + 1) & (KeyCount - 1);
                cache.Set(key, i, s_options);
                cache.TryGetValue(key, out _);
            }
        });

        [Benchmark]
        public void SetSameKey_WithSizeLimit() => Run(static (cache, threadId) =>
        {
            for (int i = 0; i < OperationsPerThread; i++)
            {
                cache.Set("shared", i, s_options);
            }
        });

        [Benchmark]
        public void SetAndRemove_WithSizeLimit() => Run(static (cache, threadId) =>
        {
            int key = threadId * 97;
            for (int i = 0; i < OperationsPerThread; i++)
            {
                key = (key + 1) & (KeyCount - 1);
                cache.Set(key, i, s_options);
                cache.Remove(key);
            }
        });

        private void Run(Action<MemoryCache, int> work)
        {
            using var barrier = new Barrier(ThreadCount);
            var workers = new Task[ThreadCount];
            for (int t = 0; t < ThreadCount; t++)
            {
                int threadId = t;
                workers[t] = Task.Factory.StartNew(
                    () =>
                    {
                        barrier.SignalAndWait();
                        work(_cache, threadId);
                    },
                    CancellationToken.None,
                    TaskCreationOptions.LongRunning,
                    TaskScheduler.Default);
            }

            Task.WaitAll(workers);
        }
    }
}
