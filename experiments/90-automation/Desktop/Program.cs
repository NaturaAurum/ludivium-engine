using System;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Text.Json;
using System.Threading;
using Ludivium.Baseline;
#if LUDIVIUM_AUTOMATION
using Ludivium.Automation;
#endif

namespace Ludivium.Baseline.Desktop;

internal static class Program
{
    private static int Main(string[] args)
    {
        CultureInfo.CurrentCulture = CultureInfo.InvariantCulture;
        if (args.Length == 0)
        {
            Console.Error.WriteLine("Usage: Ludivium.Baseline.Desktop --replay | --bench-loop [...] | --hold-ms <ms> | --serve [...]");
            return 2;
        }

        switch (args[0])
        {
            case "--replay":
                return RunReplay();
            case "--hold-ms":
            {
                int ms = args.Length >= 2 && int.TryParse(args[1], out int parsed) && parsed > 0 ? parsed : 500;
                RunReplay();
                Thread.Sleep(ms);
                return 0;
            }
            case "--bench-loop":
                return RunBenchLoop(args[1..]);
#if LUDIVIUM_AUTOMATION
            case "--serve":
                return NativeSocketServer.Run(args[1..]);
#endif
            default:
                Console.Error.WriteLine($"Unsupported command mode: {args[0]}");
                return 2;
        }
    }

    private static int RunReplay()
    {
        var session = new BaselineGameSession(0);
        EngineInputEvent[] baseline =
        [
            new(1, 0, "R"),
            new(2, 0, "R"),
            new(3, 0, "D"),
            new(4, 0, "R"),
            new(5, 0, "U"),
            new(6, 0, "L"),
            new(7, 0, "D"),
        ];
        var err = session.TryEnqueueInputs(baseline, out int accepted);
        if (err is not null || accepted != 7)
        {
            Console.Error.WriteLine($"Enqueue failed: {err?.Code ?? "COUNT_MISMATCH"}");
            return 1;
        }
        var stepErr = session.StepTicks(7, out int tick);
        if (stepErr is not null || tick != 7)
        {
            Console.Error.WriteLine($"Step failed: {stepErr?.Code ?? "TICK_MISMATCH"}");
            return 1;
        }
        var snap = session.GetStateSnapshot();
        if (snap.X != 10 || snap.Y != 9 || snap.Tick != 7)
        {
            Console.Error.WriteLine($"Unexpected final state: ({snap.X},{snap.Y}) at tick {snap.Tick}");
            return 1;
        }
        Console.WriteLine($"{{\"ok\":true,\"tick\":{snap.Tick},\"x\":{snap.X},\"y\":{snap.Y}}}");
        return 0;
    }

    private static int RunBenchLoop(string[] args)
    {
        int warmup = 16;
        int samples = 120;
        int ticksPerSample = 4096;

        for (int i = 0; i < args.Length - 1; i++)
        {
            switch (args[i])
            {
                case "--warmup": warmup = int.Parse(args[++i], CultureInfo.InvariantCulture); break;
                case "--samples": samples = int.Parse(args[++i], CultureInfo.InvariantCulture); break;
                case "--ticks-per-sample": ticksPerSample = int.Parse(args[++i], CultureInfo.InvariantCulture); break;
            }
        }

        var session = new BaselineGameSession(0);
#if LUDIVIUM_AUTOMATION
        const bool automationLinked = true;
        var dispatcher = new AutomationDispatcher(
            session,
            new AutomationHostInfo("native-socket", "desktop-coreclr", "debug", "manual", false, false));
#else
        const bool automationLinked = false;
#endif

        int checksum = 0;
        for (int w = 0; w < warmup; w++)
        {
            for (int t = 0; t < ticksPerSample; t++)
            {
                checksum += session.StepIdleTickDirect();
#if LUDIVIUM_AUTOMATION
                dispatcher.DrainAtTickBoundary();
#endif
            }
        }

        int gc0Before = GC.CollectionCount(0);
        int gc1Before = GC.CollectionCount(1);
        int gc2Before = GC.CollectionCount(2);
        long allocBefore = GC.GetAllocatedBytesForCurrentThread();

        var nsPerTickSamples = new double[samples];
        for (int s = 0; s < samples; s++)
        {
            long start = Stopwatch.GetTimestamp();
            for (int t = 0; t < ticksPerSample; t++)
            {
                checksum += session.StepIdleTickDirect();
#if LUDIVIUM_AUTOMATION
                dispatcher.DrainAtTickBoundary();
#endif
            }
            double elapsedNs = Stopwatch.GetElapsedTime(start).TotalNanoseconds;
            nsPerTickSamples[s] = elapsedNs / ticksPerSample;
        }

        long allocAfter = GC.GetAllocatedBytesForCurrentThread();
        long totalTicks = (long)samples * ticksPerSample;
        double bytesPerTick = (double)(allocAfter - allocBefore) / totalTicks;

        Array.Sort(nsPerTickSamples);
        double p50 = Percentile(nsPerTickSamples, 0.50);
        double p95 = Percentile(nsPerTickSamples, 0.95);
        double mean = 0;
        for (int i = 0; i < nsPerTickSamples.Length; i++)
            mean += nsPerTickSamples[i];
        mean /= nsPerTickSamples.Length;

        if (checksum == int.MinValue)
            Console.Error.WriteLine("unreachable");

        Console.WriteLine(string.Format(
            CultureInfo.InvariantCulture,
            "{{\"automationLinked\":{0},\"samples\":{1},\"ticksPerSample\":{2},\"meanNsPerTick\":{3:F3},\"p50NsPerTick\":{4:F3},\"p95NsPerTick\":{5:F3},\"minNsPerTick\":{6:F3},\"maxNsPerTick\":{7:F3},\"bytesPerTick\":{8:F6},\"gc0\":{9},\"gc1\":{10},\"gc2\":{11}}}",
            automationLinked ? "true" : "false",
            samples,
            ticksPerSample,
            mean,
            p50,
            p95,
            nsPerTickSamples[0],
            nsPerTickSamples[^1],
            bytesPerTick,
            GC.CollectionCount(0) - gc0Before,
            GC.CollectionCount(1) - gc1Before,
            GC.CollectionCount(2) - gc2Before));
        return 0;
    }

    private static double Percentile(double[] sorted, double p)
    {
        if (sorted.Length == 0) return 0;
        double idx = (sorted.Length - 1) * p;
        int lo = (int)Math.Floor(idx);
        int hi = (int)Math.Ceiling(idx);
        if (lo == hi) return sorted[lo];
        return sorted[lo] + (sorted[hi] - sorted[lo]) * (idx - lo);
    }
}
