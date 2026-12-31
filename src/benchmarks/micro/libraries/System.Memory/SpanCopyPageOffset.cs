// Licensed to the .NET Foundation under one or more agreements.
// The .NET Foundation licenses this file to you under the MIT license.
// See the LICENSE file in the project root for more information.

using System.Runtime.InteropServices;
using BenchmarkDotNet.Attributes;
using BenchmarkDotNet.Extensions;
using MicroBenchmarks;

namespace System.Memory
{
    /// <summary>
    /// Copies whole pages between buffers whose addresses differ by a chosen amount modulo 4096.
    /// The cost of some memmove implementations depends on that offset, so the buffers are at fixed
    /// positions in native memory instead of wherever the GC happens to place two arrays.
    /// </summary>
    [BenchmarkCategory(Categories.Runtime, Categories.Libraries, Categories.Span)]
    public unsafe class SpanCopyPageOffset
    {
        private const int PageSize = 4096;

        [Params(
            4096,    // common buffer size, larger than the memmove p/invoke threshold
            16384,   // the two buffers fill a 32 KB L1 data cache
            262144)] // large copy, still in the size range where glibc and the Windows runtime use rep movsb
        public int Size; // must be a multiple of PageSize

        // (destination - source) % PageSize
        [Params(
            0,   // same position within a page
            12,  // very slow with rep movsb on AMD Zen 3 and Zen 4 (glibc bug 30994); arrays can land here on CoreCLR wasm
            24)] // moderately slow with rep movsb on Zen 4; arrays can land here on 64-bit, as CopyTo<Int32> does in the lab
        public int PageOffset;

        private byte* _source;
        private byte* _destination;

        [GlobalSetup]
        public void Setup()
        {
            _source = (byte*)NativeMemory.AlignedAlloc((nuint)(2 * Size + PageOffset), PageSize);
            _destination = _source + Size + PageOffset;

            ValuesGenerator.Array<byte>(Size).CopyTo(new System.Span<byte>(_source, Size));
        }

        [GlobalCleanup]
        public void Cleanup() => NativeMemory.AlignedFree(_source);

        [Benchmark]
        public void CopyTo() => new System.Span<byte>(_source, Size).CopyTo(new System.Span<byte>(_destination, Size));
    }
}
