using Microsoft.Diagnostics.Tracing;
using Microsoft.Diagnostics.Tracing.Parsers.Kernel;
using Microsoft.Diagnostics.Tracing.Session;
using Reporting;
using System;
using System.Collections.Generic;
using System.Diagnostics.Tracing;

namespace ScenarioMeasurement;

public class InnerLoopParser : IParser
{
    private readonly bool useLoggingExtension = false;

    public InnerLoopParser()
    {

    }
    public InnerLoopParser(bool _useLoggingExtension)
    {
        useLoggingExtension = !_useLoggingExtension;
    }
    public void EnableKernelProvider(ITraceSession kernel)
    {
        kernel.EnableKernelProvider(TraceSessionManager.KernelKeyword.Process, TraceSessionManager.KernelKeyword.Thread, TraceSessionManager.KernelKeyword.ContextSwitch);
    }

    public void EnableUserProviders(ITraceSession user)
    {
        user.EnableUserProvider("InnerLoopMarkerEventSource", TraceEventLevel.Verbose);
        if(useLoggingExtension)
        {
            user.EnableUserProvider("Microsoft-Extensions-Logging", TraceEventLevel.Verbose);
            // On Linux each EnableUserProvider call replaces the single COMPlus_EventSourceFilter value,
            // so the Hosting provider is only added where providers are enabled independently (ETW).
            if (OperatingSystem.IsWindows())
            {
                user.EnableUserProvider(AspNetCoreHostingProvider, TraceEventLevel.Informational);
            }
        }
    }

    private const string AspNetCoreHostingProvider = "Microsoft.AspNetCore.Hosting";
    private const int ServerReadyEventId = 6;
    private static readonly Guid AspNetCoreHostingProviderGuid = TraceEventProviders.GetEventSourceGuidFromName(AspNetCoreHostingProvider);

    // ServerReady is emitted by GenericWebHostService right after the server starts. Hosts that don't
    // register the EventSource logger (e.g. the Blazor WASM gateway, built with CreateSlimBuilder) never
    // log "Hosting started" over ETW, but still emit this event.
    private static bool IsServerReady(TraceEvent evt) =>
        evt.ProviderGuid == AspNetCoreHostingProviderGuid &&
        ((int)evt.ID == ServerReadyEventId || evt.EventName == "ServerReady");

    public IEnumerable<Counter> Parse(string mergeTraceFile, string processName, IList<int> pids, string commandLine)
    {
        var results = new List<double>();
        var threadTimes = new List<double>();
        double threadTime = 0;
        var ins = new Dictionary<int, double>();
        double start = -1;
        int? pid = null;
        // The armed launcher and every process it (transitively) starts, e.g. the app or dev server/gateway child.
        var processTree = new HashSet<int>();
        var firstRun = new List<List<double>>();
        var secondRun = new List<List<double>>();
        using (var source = new TraceSourceManager(mergeTraceFile))
        {

            source.Kernel.ProcessStart += evt =>
            {
                if (!pid.HasValue)
                {
                    if (ParserUtility.MatchProcessStart(evt, source, processName, pids, commandLine))
                    {
                        pid = evt.ProcessID;
                        start = evt.TimeStampRelativeMSec;
                        processTree.Clear();
                        processTree.Add(evt.ProcessID);
                    }
                }
                else if (evt is ProcessTraceData processStart && processTree.Contains(processStart.ParentID))
                {
                    processTree.Add(processStart.ProcessID);
                }
            };

            // Readiness markers are only accepted from the armed process tree, so an unrelated host on the machine
            // can't end the interval. Kernel parent IDs are only relied on for ETW (Windows) traces.
            bool IsFromArmedProcessTree(TraceEvent evt) => !source.IsWindows || processTree.Contains(evt.ProcessID);

            if (source.IsWindows)
            {
                ((ETWTraceEventSource)source.Source).Kernel.ThreadCSwitch += evt =>
                {
                    if (!pid.HasValue) // we're currently in a measurement interval
                        return;

                    if (evt.NewProcessID != pid && evt.OldProcessID != pid)
                        return; // but this isn't our process

                    if (evt.OldProcessID == pid) // this is a switch out from our process
                    {
                        if (ins.TryGetValue(evt.OldThreadID, out var value)) // had we ever recorded a switch in for this thread?
                        {
                            threadTime += evt.TimeStampRelativeMSec - value;
                            ins.Remove(evt.OldThreadID);
                        }
                    }
                    else // this is a switch in to our process
                    {
                        ins[evt.NewThreadID] = evt.TimeStampRelativeMSec;
                    }
                };
            }

            // Records one result per armed launch; later markers for the same launch are ignored because pid is cleared.
            void EndInterval(TraceEvent evt)
            {
                if (!pid.HasValue)
                    return;
                results.Add(evt.TimeStampRelativeMSec - start);
                pid = null;
                start = 0;
                processTree.Clear();
                if (source.IsWindows)
                {
                    threadTimes.Add(threadTime);
                    threadTime = 0;
                }
            }

            if(useLoggingExtension)
            {
                // The interval ends at whichever comes first: "Hosting started" or ServerReady.
                source.Source.Dynamic.AddCallbackForProviderEvent("Microsoft-Extensions-Logging", "FormattedMessage", evt =>
                {
                    if(evt.PayloadString(5).ToLower() == "hosting started" && IsFromArmedProcessTree(evt))
                    {
                        EndInterval(evt);
                    }
                });
                source.Source.Dynamic.All += evt =>
                {
                    if (IsServerReady(evt) && IsFromArmedProcessTree(evt))
                    {
                        EndInterval(evt);
                    }
                };
                // If the provider's manifest wasn't captured, the event is only dispatched as unhandled.
                source.Source.UnhandledEvents += evt =>
                {
                    if (IsServerReady(evt) && IsFromArmedProcessTree(evt))
                    {
                        EndInterval(evt);
                    }
                };
            }
            else
            {
                source.Kernel.ProcessStop += evt =>
                {
                    if (pid.HasValue && ParserUtility.MatchSingleProcessID(evt, source, (int)pid))
                    {
                        EndInterval(evt);
                    }
                };
            }

            source.Source.Dynamic.AddCallbackForProviderEvent("InnerLoopMarkerEventSource", "Split", evt =>
            {
                if(firstRun.Count == 0)
                {
                    firstRun.Add(new List<double>());
                    firstRun.Add(new List<double>());
                }
                firstRun[0].AddRange(results);
                firstRun[1].AddRange(threadTimes);
                results = new List<double>(); 
                threadTimes = new List<double>();
            });

            source.Source.Dynamic.AddCallbackForProviderEvent("InnerLoopMarkerEventSource", "EndIteration", evt =>
            {
                if(secondRun.Count == 0)
                {
                    secondRun.Add(new List<double>());
                    secondRun.Add(new List<double>());
                }
                secondRun[0].AddRange(results);
                secondRun[1].AddRange(threadTimes);
                results = new List<double>(); 
                threadTimes = new List<double>();
            });

            source.Process();
        }

        var diffGS = new List<double>();
        var diffTOT = new List<double>();
        for(var i = 0; i < firstRun[0].Count; i++)
        {
            diffGS.Add(firstRun[0][i] - secondRun[0][i]);
        }
        for(var i = 0; i < firstRun[1].Count; i++)
        {
            diffTOT.Add(firstRun[1][i] - secondRun[1][i]);
        }

        return new[] {
            new Counter() { Name = "Generic Startup First Run", MetricName = "ms", TopCounter=true, Results = firstRun[0].ToArray() },
            new Counter() { Name = "Generic Startup Second Run", MetricName = "ms", TopCounter=true, Results = secondRun[0].ToArray() },
            new Counter() { Name = "Generic Startup Diff", MetricName = "ms", DefaultCounter=true, TopCounter=true, Results = diffGS.ToArray() },
            new Counter() { Name = "Time on Thread Diff", MetricName = "ms", TopCounter=true, Results = diffTOT.ToArray() }
        };
    }
}
