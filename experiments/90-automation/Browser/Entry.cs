using System;
using System.Diagnostics;
using System.Globalization;
using System.Runtime.InteropServices.JavaScript;
using System.Runtime.Versioning;
using Ludivium.Baseline;
#if LUDIVIUM_AUTOMATION
using Ludivium.Automation;
#endif

[assembly: SupportedOSPlatform("browser")]

namespace Ludivium.Baseline.Browser;

internal static partial class Entry
{
    private static readonly BaselineGameSession Session = new(0);
    private static readonly ExactRationalClock Clock = new();

#if LUDIVIUM_AUTOMATION
    private static AutomationDispatcher? _dispatcher;
    private static string _stepMode = "manual";

    [JSExport]
    internal static void InitAutomation(string stepMode, bool captureAvailable, bool domMirrorAvailable)
    {
        _stepMode = stepMode is "realtime" ? "realtime" : "manual";
        Session.Reset(0);
        Clock.Reset();
        _dispatcher = new AutomationDispatcher(
            Session,
            new AutomationHostInfo(
                Transport: "web-relay",
                Host: "browser-wasm",
                BuildKind: "debug",
                StepMode: _stepMode,
                CaptureAvailable: captureAvailable,
                DomMirrorAvailable: domMirrorAvailable));
    }

    [JSExport]
    internal static string DispatchAtTickBoundary(string rawJson)
    {
        var dispatcher = _dispatcher ?? throw new InvalidOperationException("Automation not initialized.");
        return dispatcher.ExecuteDirectAtTickBoundary(rawJson);
    }

    [JSExport]
    internal static string DrainDeferredResponses()
    {
        var dispatcher = _dispatcher ?? throw new InvalidOperationException("Automation not initialized.");
        return dispatcher.DrainDeferredResponses();
    }

    [JSExport]
    internal static int AdvanceRealtimeFrame(double deltaMs)
    {
        if (_stepMode != "realtime")
            return 0;
        long deltaNs = (long)Math.Round(deltaMs * 1_000_000.0);
        int ticks = Clock.ConsumeDeltaNs(deltaNs);
        for (int i = 0; i < ticks; i++)
        {
            Session.StepTicks(1, out _);
            _dispatcher?.EvaluatePendingWaits();
        }
        return ticks;
    }

    [JSExport]
    internal static string GetRenderFrameJson()
    {
        var dispatcher = _dispatcher ?? throw new InvalidOperationException("Automation not initialized.");
        return dispatcher.GetRenderFrameJson();
    }
#endif

    [JSExport]
    internal static string RunBaselineReplay()
    {
        Session.Reset(0);
        EngineInputEvent[] events =
        [
            new(1, 0, "R"),
            new(2, 0, "R"),
            new(3, 0, "D"),
            new(4, 0, "R"),
            new(5, 0, "U"),
            new(6, 0, "L"),
            new(7, 0, "D"),
        ];
        if (Session.TryEnqueueInputs(events, out _) is { } err)
            return $"{{\"ok\":false,\"code\":\"{err.Code}\"}}";
        if (Session.StepTicks(7, out _) is { } stepErr)
            return $"{{\"ok\":false,\"code\":\"{stepErr.Code}\"}}";
        var snap = Session.GetStateSnapshot();
        var frame = Session.GetRenderFrame();
        return string.Format(
            CultureInfo.InvariantCulture,
            "{{\"ok\":true,\"tick\":{0},\"x\":{1},\"y\":{2},\"spriteX\":{3},\"spriteY\":{4},\"width\":{5},\"height\":{6}}}",
            snap.Tick, snap.X, snap.Y, frame.SpriteX, frame.SpriteY, frame.Width, frame.Height);
    }

    [JSExport]
    internal static string BenchIdleTicks(int warmup, int samples, int ticksPerSample)
    {
        var benchSession = new BaselineGameSession(0);
#if LUDIVIUM_AUTOMATION
        const bool automationLinked = true;
        var benchDispatcher = new AutomationDispatcher(
            benchSession,
            new AutomationHostInfo("web-relay", "browser-wasm", "debug", "manual", false, false));
#else
        const bool automationLinked = false;
#endif

        int checksum = 0;
        for (int w = 0; w < warmup; w++)
        {
            for (int t = 0; t < ticksPerSample; t++)
            {
                checksum += benchSession.StepIdleTickDirect();
#if LUDIVIUM_AUTOMATION
                benchDispatcher.DrainAtTickBoundary();
#endif
            }
        }

        int gc0Before = GC.CollectionCount(0);
        long allocBefore = GC.GetAllocatedBytesForCurrentThread();
        var nsPerTickSamples = new double[samples];
        for (int s = 0; s < samples; s++)
        {
            long start = Stopwatch.GetTimestamp();
            for (int t = 0; t < ticksPerSample; t++)
            {
                checksum += benchSession.StepIdleTickDirect();
#if LUDIVIUM_AUTOMATION
                benchDispatcher.DrainAtTickBoundary();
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
            return "{}";

        return string.Format(
            CultureInfo.InvariantCulture,
            "{{\"automationLinked\":{0},\"samples\":{1},\"ticksPerSample\":{2},\"meanNsPerTick\":{3:F3},\"p50NsPerTick\":{4:F3},\"p95NsPerTick\":{5:F3},\"minNsPerTick\":{6:F3},\"maxNsPerTick\":{7:F3},\"bytesPerTick\":{8:F6},\"gc0\":{9}}}",
            automationLinked ? "true" : "false",
            samples,
            ticksPerSample,
            mean,
            p50,
            p95,
            nsPerTickSamples[0],
            nsPerTickSamples[^1],
            bytesPerTick,
            GC.CollectionCount(0) - gc0Before);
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

    private static void Main() { }
}
