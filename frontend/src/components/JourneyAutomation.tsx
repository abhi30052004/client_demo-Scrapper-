import { FormEvent, useEffect, useMemo, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  ChevronUp,
  Download,
  Loader2,
  Play,
  Plus,
  RotateCcw,
  Route,
  ShieldCheck,
  SkipForward,
  SlidersHorizontal,
  Trash2,
  XCircle,
} from "lucide-react";
import { fetchJourneyPresets, resolveApiUrl, runJourney } from "../api";
import type {
  ExecutionRecord,
  JourneyPreset,
  JourneyRequestPayload,
  JourneyResponse,
  JourneyStepResult,
  JourneyStepSpec,
  JourneyType,
} from "../types";

interface JourneyAutomationProps {
  onJourneyComplete: (execution: ExecutionRecord) => Promise<void> | void;
  inspectedExecution?: ExecutionRecord | null;
}

const DEFAULT_CUSTOM_STEP: JourneyStepSpec = {
  action: "verify_state",
  label: "Verify page heading",
  verify_selector: "h1",
  optional: false,
  capture_screenshot: true,
};

function StepStatusBadge({ status }: { status: JourneyStepResult["status"] }) {
  if (status === "completed") {
    return (
      <span className="inline-flex items-center gap-1 rounded-full bg-emerald-500/15 px-2 py-0.5 text-[11px] font-medium text-emerald-300 ring-1 ring-emerald-500/30">
        <CheckCircle2 className="h-3 w-3" />
        Completed
      </span>
    );
  }
  if (status === "skipped") {
    return (
      <span className="inline-flex items-center gap-1 rounded-full bg-slate-700/60 px-2 py-0.5 text-[11px] font-medium text-slate-300 ring-1 ring-slate-600">
        <SkipForward className="h-3 w-3" />
        Skipped
      </span>
    );
  }
  return (
    <span className="inline-flex items-center gap-1 rounded-full bg-rose-500/15 px-2 py-0.5 text-[11px] font-medium text-rose-300 ring-1 ring-rose-500/30">
      <XCircle className="h-3 w-3" />
      Failed
    </span>
  );
}

export default function JourneyAutomation({
  onJourneyComplete,
  inspectedExecution,
}: JourneyAutomationProps) {
  const [presets, setPresets] = useState<JourneyPreset[]>([]);
  const [presetsError, setPresetsError] = useState<string | null>(null);

  const [journeyType, setJourneyType] = useState<JourneyType>("uswitch");
  const [websiteUrl, setWebsiteUrl] = useState("https://www.uswitch.com/mobiles/");
  const [brand, setBrand] = useState("Apple");
  const [deviceModel, setDeviceModel] = useState("iPhone 18 Pro Max");
  const [customDevice, setCustomDevice] = useState("");
  const [storage, setStorage] = useState("");
  const [colour, setColour] = useState("");
  const [contractTerm, setContractTerm] = useState("");
  const [planPreference, setPlanPreference] = useState("");
  const [includeAddons, setIncludeAddons] = useState(false);
  const [includeInsurance, setIncludeInsurance] = useState(false);
  const [addToBasket, setAddToBasket] = useState(true);
  const [showAdvanced, setShowAdvanced] = useState(false);
  const [customSteps, setCustomSteps] = useState<JourneyStepSpec[]>([DEFAULT_CUSTOM_STEP]);

  const [isRunning, setIsRunning] = useState(false);
  const [liveStatus, setLiveStatus] = useState<"idle" | "running" | "completed" | "failed">("idle");
  const [requestError, setRequestError] = useState<string | null>(null);
  const [journeyResult, setJourneyResult] = useState<JourneyResponse | null>(null);
  const [activeStepIdx, setActiveStepIdx] = useState(0);
  const [lastPayload, setLastPayload] = useState<JourneyRequestPayload | null>(null);

  useEffect(() => {
    let active = true;
    fetchJourneyPresets()
      .then((res) => {
        if (!active) return;
        setPresets(res.presets);
        setPresetsError(null);
      })
      .catch((err) => {
        if (!active) return;
        setPresetsError(err instanceof Error ? err.message : "Failed to load journey presets.");
      });
    return () => {
      active = false;
    };
  }, []);

  // Load historical journey execution into viewer when user opens one from History
  useEffect(() => {
    if (!inspectedExecution || inspectedExecution.execution_type !== "journey") return;
    setJourneyResult({
      execution: inspectedExecution,
      journey_type: inspectedExecution.journey_name || "journey",
      steps: inspectedExecution.journey_steps || [],
      selected_options: inspectedExecution.selected_options || {},
      discovered_options: inspectedExecution.discovered_options || {},
      pricing_summary: inspectedExecution.pricing_summary || {},
    });
    setLiveStatus(inspectedExecution.status === "failed" ? "failed" : "completed");
    setRequestError(inspectedExecution.error_details || null);
    setActiveStepIdx(0);
  }, [inspectedExecution]);

  const activePreset = useMemo(() => {
    if (journeyType === "auto") {
      if (websiteUrl.toLowerCase().includes("three.co.uk")) {
        return presets.find((p) => p.id === "three_uk") || null;
      }
      if (websiteUrl.toLowerCase().includes("uswitch.com")) {
        return presets.find((p) => p.id === "uswitch") || null;
      }
      return null;
    }
    return presets.find((p) => p.id === journeyType) || null;
  }, [presets, journeyType, websiteUrl]);

  const availableBrands = useMemo(() => {
    if (activePreset) return activePreset.brands;
    if (journeyType === "auto") {
      return Array.from(new Set(presets.flatMap((p) => p.brands)));
    }
    return [];
  }, [activePreset, journeyType, presets]);

  const availableDevices = useMemo(() => {
    if (activePreset) {
      if (brand && activePreset.devices_by_brand[brand]) {
        return activePreset.devices_by_brand[brand];
      }
      return Object.values(activePreset.devices_by_brand).flat();
    }
    if (journeyType === "auto") {
      const merged = presets.flatMap((p) =>
        brand && p.devices_by_brand[brand]
          ? p.devices_by_brand[brand]
          : Object.values(p.devices_by_brand).flat()
      );
      return Array.from(new Set(merged));
    }
    return [];
  }, [activePreset, brand, journeyType, presets]);

  const handleJourneyTypeChange = (nextType: JourneyType) => {
    setJourneyType(nextType);
    const preset = presets.find((p) => p.id === nextType);
    if (preset) {
      setWebsiteUrl(preset.default_url);
      const nextBrand = preset.brands[0] || "";
      setBrand(nextBrand);
      const nextDevices = nextBrand ? preset.devices_by_brand[nextBrand] || [] : [];
      setDeviceModel(nextDevices[0] || "");
    }
  };

  const handleBrandChange = (nextBrand: string) => {
    setBrand(nextBrand);
    const nextDevices = activePreset?.devices_by_brand[nextBrand] || [];
    setDeviceModel(nextDevices[0] || "");
  };

  const buildPayload = (): JourneyRequestPayload => {
    const payload: JourneyRequestPayload = {
      website_url: websiteUrl.trim() || undefined,
      journey_type: journeyType,
      brand: brand.trim() || undefined,
      device_model: deviceModel.trim() || undefined,
      custom_device: customDevice.trim() || undefined,
      storage: storage.trim() || undefined,
      colour: colour.trim() || undefined,
      contract_term: contractTerm.trim() || undefined,
      plan_preference: planPreference.trim() || undefined,
      include_addons: includeAddons,
      include_insurance: includeInsurance,
      add_to_basket: addToBasket,
    };
    if (journeyType === "custom") {
      payload.steps = customSteps;
    }
    return payload;
  };

  const executeJourney = async (payload: JourneyRequestPayload) => {
    setIsRunning(true);
    setLiveStatus("running");
    setRequestError(null);
    setLastPayload(payload);
    try {
      const res = await runJourney(payload);
      setJourneyResult(res);
      setActiveStepIdx(0);
      if (res.execution.status === "completed") {
        setLiveStatus("completed");
      } else {
        setLiveStatus("failed");
        setRequestError(res.execution.error_details || "Journey failed.");
      }
      await onJourneyComplete(res.execution);
    } catch (err) {
      setLiveStatus("failed");
      setRequestError(err instanceof Error ? err.message : "Failed to execute journey.");
    } finally {
      setIsRunning(false);
    }
  };

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    await executeJourney(buildPayload());
  };

  const handleRetry = async () => {
    if (!lastPayload || isRunning) return;
    await executeJourney(lastPayload);
  };

  const steps = journeyResult?.steps || [];
  const currentStep = steps[activeStepIdx] || null;
  const selectedEntries = Object.entries(journeyResult?.selected_options || {});
  const discoveredEntries = Object.entries(journeyResult?.discovered_options || {});
  const pricingEntries = Object.entries(journeyResult?.pricing_summary || {});

  return (
    <section className="rounded-2xl border border-slate-800 bg-slate-900/70 p-6 shadow-xl">
      <div className="flex flex-wrap items-center justify-between gap-4 border-b border-slate-800 pb-4">
        <div className="flex items-center gap-3">
          <div className="flex h-9 w-9 items-center justify-center rounded-xl bg-emerald-500/15 text-emerald-400 ring-1 ring-emerald-500/30">
            <Route className="h-5 w-5" />
          </div>
          <div>
            <h2 className="text-base font-semibold text-white">Journey Automation</h2>
            <p className="text-xs text-slate-400">
              Multi-step Playwright interactions with dynamic variant discovery, state verification, and step screenshots.
            </p>
          </div>
        </div>

        <div className="flex items-center gap-2 text-xs">
          {liveStatus !== "idle" && (
            <span
              className={`inline-flex items-center gap-1.5 rounded-full px-3 py-1 font-medium ring-1 ${
                liveStatus === "completed"
                  ? "bg-emerald-500/15 text-emerald-300 ring-emerald-500/30"
                  : liveStatus === "failed"
                  ? "bg-rose-500/15 text-rose-300 ring-rose-500/30"
                  : "bg-amber-500/15 text-amber-300 ring-amber-500/30"
              }`}
            >
              {liveStatus === "running" && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
              {liveStatus === "completed" && <CheckCircle2 className="h-3.5 w-3.5" />}
              {liveStatus === "failed" && <XCircle className="h-3.5 w-3.5" />}
              Status: {liveStatus}
            </span>
          )}
        </div>
      </div>

      {presetsError && (
        <div className="mt-4 rounded-xl border border-amber-500/30 bg-amber-500/10 px-4 py-2.5 text-xs text-amber-200">
          Could not load presets from backend ({presetsError}). Manual inputs remain available.
        </div>
      )}

      <form onSubmit={handleSubmit} className="mt-5 space-y-4">
        <div className="grid gap-4 md:grid-cols-2 lg:grid-cols-4">
          <label className="block text-xs font-medium text-slate-300">
            Website Journey
            <select
              value={journeyType}
              onChange={(e) => handleJourneyTypeChange(e.target.value as JourneyType)}
              disabled={isRunning}
              className="mt-1.5 w-full rounded-xl border border-slate-700 bg-slate-950 px-3 py-2.5 text-sm text-white focus:border-indigo-500 focus:outline-none"
            >
              <option value="uswitch">Uswitch Mobile Deals</option>
              <option value="three_uk">Three UK Shop Configurator</option>
              <option value="auto">Auto-detect from URL</option>
              <option value="custom">Custom Configurable Steps</option>
            </select>
          </label>

          <label className="block text-xs font-medium text-slate-300 lg:col-span-3">
            Website URL
            <input
              type="url"
              required
              value={websiteUrl}
              onChange={(e) => setWebsiteUrl(e.target.value)}
              placeholder="https://www.uswitch.com/mobiles/ or https://www.three.co.uk/"
              disabled={isRunning}
              className="mt-1.5 w-full rounded-xl border border-slate-700 bg-slate-950 px-3.5 py-2.5 text-sm text-white placeholder-slate-500 focus:border-indigo-500 focus:outline-none"
            />
          </label>
        </div>

        {journeyType !== "custom" && (
          <>
            <div className="grid gap-4 md:grid-cols-3">
              <label className="block text-xs font-medium text-slate-300">
                Brand
                {availableBrands.length > 0 ? (
                  <select
                    value={brand}
                    onChange={(e) => handleBrandChange(e.target.value)}
                    disabled={isRunning}
                    className="mt-1.5 w-full rounded-xl border border-slate-700 bg-slate-950 px-3 py-2.5 text-sm text-white focus:border-indigo-500 focus:outline-none"
                  >
                    <option value="">Any / Auto</option>
                    {availableBrands.map((b) => (
                      <option key={b} value={b}>
                        {b}
                      </option>
                    ))}
                  </select>
                ) : (
                  <input
                    type="text"
                    value={brand}
                    onChange={(e) => setBrand(e.target.value)}
                    placeholder="e.g. Apple or Samsung"
                    disabled={isRunning}
                    className="mt-1.5 w-full rounded-xl border border-slate-700 bg-slate-950 px-3 py-2.5 text-sm text-white placeholder-slate-500 focus:border-indigo-500 focus:outline-none"
                  />
                )}
              </label>

              <label className="block text-xs font-medium text-slate-300">
                Device Model
                {availableDevices.length > 0 ? (
                  <select
                    value={deviceModel}
                    onChange={(e) => setDeviceModel(e.target.value)}
                    disabled={isRunning}
                    className="mt-1.5 w-full rounded-xl border border-slate-700 bg-slate-950 px-3 py-2.5 text-sm text-white focus:border-indigo-500 focus:outline-none"
                  >
                    <option value="">Select preset model...</option>
                    {availableDevices.map((d) => (
                      <option key={d} value={d}>
                        {d}
                      </option>
                    ))}
                  </select>
                ) : (
                  <input
                    type="text"
                    value={deviceModel}
                    onChange={(e) => setDeviceModel(e.target.value)}
                    placeholder="e.g. iPhone 18 Pro Max"
                    disabled={isRunning}
                    className="mt-1.5 w-full rounded-xl border border-slate-700 bg-slate-950 px-3 py-2.5 text-sm text-white placeholder-slate-500 focus:border-indigo-500 focus:outline-none"
                  />
                )}
              </label>

              <label className="block text-xs font-medium text-slate-300">
                Custom Device (overrides preset)
                <input
                  type="text"
                  value={customDevice}
                  onChange={(e) => setCustomDevice(e.target.value)}
                  placeholder="e.g. Samsung Galaxy S26 Ultra"
                  disabled={isRunning}
                  className="mt-1.5 w-full rounded-xl border border-slate-700 bg-slate-950 px-3 py-2.5 text-sm text-white placeholder-slate-500 focus:border-indigo-500 focus:outline-none"
                />
              </label>
            </div>

            <div>
              <button
                type="button"
                onClick={() => setShowAdvanced((prev) => !prev)}
                className="inline-flex items-center gap-2 rounded-xl border border-slate-700 bg-slate-950 px-3.5 py-2 text-xs font-medium text-slate-300 transition hover:border-slate-500 hover:text-white"
              >
                <SlidersHorizontal className="h-3.5 w-3.5" />
                Variant, Plan &amp; Basket Options
                {showAdvanced ? (
                  <ChevronUp className="h-3.5 w-3.5" />
                ) : (
                  <ChevronDown className="h-3.5 w-3.5" />
                )}
              </button>

              {showAdvanced && (
                <div className="mt-3 space-y-3 rounded-xl border border-slate-800 bg-slate-950/60 p-4">
                  <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
                    <label className="block text-xs font-medium text-slate-400">
                      Preferred Storage (optional)
                      <input
                        type="text"
                        value={storage}
                        onChange={(e) => setStorage(e.target.value)}
                        placeholder="e.g. 256GB or 512GB"
                        disabled={isRunning}
                        className="mt-1 w-full rounded-lg border border-slate-800 bg-slate-900 px-3 py-2 text-xs text-white placeholder-slate-500 focus:border-indigo-500 focus:outline-none"
                      />
                    </label>
                    <label className="block text-xs font-medium text-slate-400">
                      Preferred Colour (optional)
                      <input
                        type="text"
                        value={colour}
                        onChange={(e) => setColour(e.target.value)}
                        placeholder="e.g. Black or Burgundy"
                        disabled={isRunning}
                        className="mt-1 w-full rounded-lg border border-slate-800 bg-slate-900 px-3 py-2 text-xs text-white placeholder-slate-500 focus:border-indigo-500 focus:outline-none"
                      />
                    </label>
                    <label className="block text-xs font-medium text-slate-400">
                      Contract Term (optional)
                      <input
                        type="text"
                        value={contractTerm}
                        onChange={(e) => setContractTerm(e.target.value)}
                        placeholder="e.g. 24 months or 36 months"
                        disabled={isRunning}
                        className="mt-1 w-full rounded-lg border border-slate-800 bg-slate-900 px-3 py-2 text-xs text-white placeholder-slate-500 focus:border-indigo-500 focus:outline-none"
                      />
                    </label>
                    <label className="block text-xs font-medium text-slate-400">
                      Plan Preference (optional)
                      <input
                        type="text"
                        value={planPreference}
                        onChange={(e) => setPlanPreference(e.target.value)}
                        placeholder="e.g. Unlimited or 150GB"
                        disabled={isRunning}
                        className="mt-1 w-full rounded-lg border border-slate-800 bg-slate-900 px-3 py-2 text-xs text-white placeholder-slate-500 focus:border-indigo-500 focus:outline-none"
                      />
                    </label>
                  </div>

                  {(journeyType === "three_uk" ||
                    (journeyType === "auto" && websiteUrl.toLowerCase().includes("three.co.uk"))) && (
                    <div className="flex flex-wrap items-center gap-6 border-t border-slate-800/80 pt-3 text-xs text-slate-300">
                      <label className="flex items-center gap-2">
                        <input
                          type="checkbox"
                          checked={addToBasket}
                          onChange={(e) => setAddToBasket(e.target.checked)}
                          disabled={isRunning}
                          className="h-4 w-4 rounded border-slate-600 bg-slate-900 text-indigo-600"
                        />
                        Add to Basket &amp; Verify (stops safely before checkout)
                      </label>
                      <label className="flex items-center gap-2">
                        <input
                          type="checkbox"
                          checked={includeAddons}
                          onChange={(e) => setIncludeAddons(e.target.checked)}
                          disabled={isRunning}
                          className="h-4 w-4 rounded border-slate-600 bg-slate-900 text-indigo-600"
                        />
                        Configure Add-ons
                      </label>
                      <label className="flex items-center gap-2">
                        <input
                          type="checkbox"
                          checked={includeInsurance}
                          onChange={(e) => setIncludeInsurance(e.target.checked)}
                          disabled={isRunning}
                          className="h-4 w-4 rounded border-slate-600 bg-slate-900 text-indigo-600"
                        />
                        Include Insurance
                      </label>
                    </div>
                  )}
                </div>
              )}
            </div>
          </>
        )}

        {journeyType === "custom" && (
          <div className="space-y-3 rounded-xl border border-slate-800 bg-slate-950/60 p-4">
            <div className="flex items-center justify-between">
              <span className="text-xs font-semibold uppercase tracking-wider text-slate-300">
                Custom Journey Steps ({customSteps.length})
              </span>
              <button
                type="button"
                onClick={() =>
                  setCustomSteps((prev) => [
                    ...prev,
                    { ...DEFAULT_CUSTOM_STEP, label: `Step ${prev.length + 1}` },
                  ])
                }
                className="inline-flex items-center gap-1 rounded-lg border border-slate-700 bg-slate-900 px-2.5 py-1 text-xs text-slate-200 hover:border-indigo-500"
              >
                <Plus className="h-3.5 w-3.5" />
                Add Step
              </button>
            </div>
            <div className="space-y-2">
              {customSteps.map((step, idx) => (
                <div
                  key={idx}
                  className="grid gap-2 rounded-lg border border-slate-800 bg-slate-900/70 p-2.5 sm:grid-cols-12"
                >
                  <select
                    value={step.action}
                    onChange={(e) =>
                      setCustomSteps((prev) =>
                        prev.map((s, i) =>
                          i === idx ? { ...s, action: e.target.value as JourneyStepSpec["action"] } : s
                        )
                      )
                    }
                    className="rounded-lg border border-slate-700 bg-slate-950 px-2 py-1.5 text-xs text-white sm:col-span-3"
                  >
                    <option value="click">click</option>
                    <option value="open_menu">open_menu</option>
                    <option value="select_dropdown">select_dropdown</option>
                    <option value="expand_see_more">expand_see_more</option>
                    <option value="read_variants">read_variants</option>
                    <option value="select_storage">select_storage</option>
                    <option value="select_colour">select_colour</option>
                    <option value="select_plan">select_plan</option>
                    <option value="select_addon">select_addon</option>
                    <option value="select_insurance">select_insurance</option>
                    <option value="add_to_basket">add_to_basket</option>
                    <option value="verify_state">verify_state</option>
                    <option value="wait">wait</option>
                  </select>
                  <input
                    type="text"
                    value={step.label}
                    onChange={(e) =>
                      setCustomSteps((prev) =>
                        prev.map((s, i) => (i === idx ? { ...s, label: e.target.value } : s))
                      )
                    }
                    placeholder="Step label"
                    className="rounded-lg border border-slate-700 bg-slate-950 px-2 py-1.5 text-xs text-white sm:col-span-3"
                  />
                  <input
                    type="text"
                    value={step.selector || ""}
                    onChange={(e) =>
                      setCustomSteps((prev) =>
                        prev.map((s, i) => (i === idx ? { ...s, selector: e.target.value } : s))
                      )
                    }
                    placeholder="CSS / Playwright selector"
                    className="rounded-lg border border-slate-700 bg-slate-950 px-2 py-1.5 text-xs text-white sm:col-span-3"
                  />
                  <input
                    type="text"
                    value={step.value || step.verify_text || ""}
                    onChange={(e) =>
                      setCustomSteps((prev) =>
                        prev.map((s, i) =>
                          i === idx
                            ? step.action === "verify_state"
                              ? { ...s, verify_text: e.target.value }
                              : { ...s, value: e.target.value }
                            : s
                        )
                      )
                    }
                    placeholder={step.action === "verify_state" ? "Expected text" : "Option / value"}
                    className="rounded-lg border border-slate-700 bg-slate-950 px-2 py-1.5 text-xs text-white sm:col-span-2"
                  />
                  <button
                    type="button"
                    disabled={customSteps.length <= 1}
                    onClick={() =>
                      setCustomSteps((prev) => prev.filter((_, i) => i !== idx))
                    }
                    className="inline-flex items-center justify-center rounded-lg border border-rose-500/30 p-1.5 text-rose-300 hover:bg-rose-500/20 disabled:opacity-40 sm:col-span-1"
                    title="Remove step"
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                  </button>
                </div>
              ))}
            </div>
          </div>
        )}

        <div className="flex flex-wrap items-center justify-between gap-3 pt-1">
          <div className="inline-flex items-center gap-2 text-xs text-slate-400">
            <ShieldCheck className="h-4 w-4 text-emerald-400" />
            Safe automation: no CAPTCHA bypass, no personal/payment data, stops before checkout.
          </div>
          <div className="flex items-center gap-2">
            {liveStatus === "failed" && lastPayload && (
              <button
                type="button"
                disabled={isRunning}
                onClick={() => void handleRetry()}
                className="inline-flex items-center gap-2 rounded-xl border border-amber-500/40 bg-amber-500/15 px-4 py-2.5 text-sm font-medium text-amber-200 hover:bg-amber-500/25 disabled:opacity-60"
              >
                <RotateCcw className="h-4 w-4" />
                Retry Journey
              </button>
            )}
            <button
              type="submit"
              disabled={isRunning}
              className="inline-flex items-center gap-2 rounded-xl bg-emerald-600 px-6 py-2.5 text-sm font-semibold text-white transition hover:bg-emerald-500 disabled:cursor-not-allowed disabled:opacity-60"
            >
              {isRunning ? (
                <>
                  <Loader2 className="h-4 w-4 animate-spin" />
                  Running Journey...
                </>
              ) : (
                <>
                  <Play className="h-4 w-4" />
                  Start Journey
                </>
              )}
            </button>
          </div>
        </div>
      </form>

      {isRunning && (
        <div className="mt-4 flex items-center gap-3 rounded-xl border border-indigo-500/30 bg-indigo-500/10 px-4 py-3 text-sm text-indigo-200">
          <Loader2 className="h-4 w-4 animate-spin text-indigo-400" />
          <span>
            Executing live Playwright journey, verifying page transitions, and capturing step screenshots...
          </span>
        </div>
      )}

      {requestError && !isRunning && (
        <div className="mt-4 rounded-xl border border-rose-500/30 bg-rose-950/40 p-4">
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-2 text-xs font-semibold uppercase tracking-wider text-rose-300">
              <AlertTriangle className="h-4 w-4" />
              Journey Error Details
            </div>
            {lastPayload && (
              <button
                type="button"
                onClick={() => void handleRetry()}
                className="inline-flex items-center gap-1 rounded-lg bg-rose-600 px-2.5 py-1 text-xs font-semibold text-white hover:bg-rose-500"
              >
                <RotateCcw className="h-3 w-3" />
                Retry
              </button>
            )}
          </div>
          <pre className="mt-2 max-h-40 overflow-auto whitespace-pre-wrap font-mono text-xs text-rose-200">
            {requestError}
          </pre>
        </div>
      )}

      {journeyResult && (
        <div className="mt-6 space-y-5 border-t border-slate-800 pt-5">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div>
              <h3 className="text-sm font-semibold text-white">
                Journey Execution: {journeyResult.journey_type}
              </h3>
              <p className="text-xs text-slate-400">
                Execution ID:{" "}
                <span className="font-mono text-slate-300">
                  {journeyResult.execution.execution_id}
                </span>
                {journeyResult.execution.duration_seconds != null && (
                  <span className="ml-2 text-indigo-300">
                    ({journeyResult.execution.duration_seconds}s)
                  </span>
                )}
              </p>
            </div>
            {journeyResult.execution.final_url && (
              <a
                href={journeyResult.execution.final_url}
                target="_blank"
                rel="noreferrer"
                className="max-w-md truncate text-xs text-indigo-300 underline hover:text-indigo-200"
              >
                {journeyResult.execution.final_url}
              </a>
            )}
          </div>

          {/* Selected Options, Discovered Options & Pricing */}
          {(selectedEntries.length > 0 || discoveredEntries.length > 0 || pricingEntries.length > 0) && (
            <div className="grid gap-4 lg:grid-cols-3">
              <div className="rounded-xl border border-slate-800 bg-slate-950/70 p-4">
                <h4 className="text-xs font-semibold uppercase tracking-wider text-slate-400">
                  Selected Options
                </h4>
                {selectedEntries.length === 0 ? (
                  <p className="mt-2 text-xs text-slate-500">None recorded.</p>
                ) : (
                  <dl className="mt-2 space-y-1.5 text-xs">
                    {selectedEntries.map(([k, v]) => (
                      <div key={k} className="flex justify-between gap-2">
                        <dt className="capitalize text-slate-400">{k.replace(/_/g, " ")}</dt>
                        <dd className="font-medium text-emerald-300">{String(v)}</dd>
                      </div>
                    ))}
                  </dl>
                )}
              </div>

              <div className="rounded-xl border border-slate-800 bg-slate-950/70 p-4">
                <h4 className="text-xs font-semibold uppercase tracking-wider text-slate-400">
                  Discovered Options
                </h4>
                {discoveredEntries.length === 0 ? (
                  <p className="mt-2 text-xs text-slate-500">None recorded.</p>
                ) : (
                  <dl className="mt-2 space-y-2 text-xs">
                    {discoveredEntries.map(([k, vals]) => (
                      <div key={k}>
                        <dt className="capitalize text-slate-400">{k.replace(/_/g, " ")}</dt>
                        <dd className="mt-1 flex flex-wrap gap-1">
                          {(Array.isArray(vals) ? vals : [String(vals)]).slice(0, 10).map((item, idx) => (
                            <span
                              key={idx}
                              className="rounded-md bg-slate-900 px-2 py-0.5 text-[11px] text-slate-200 ring-1 ring-slate-700"
                            >
                              {String(item)}
                            </span>
                          ))}
                        </dd>
                      </div>
                    ))}
                  </dl>
                )}
              </div>

              <div className="rounded-xl border border-slate-800 bg-slate-950/70 p-4">
                <h4 className="text-xs font-semibold uppercase tracking-wider text-slate-400">
                  Verified Prices &amp; State
                </h4>
                {pricingEntries.length === 0 ? (
                  <p className="mt-2 text-xs text-slate-500">No pricing data captured.</p>
                ) : (
                  <dl className="mt-2 space-y-1.5 text-xs">
                    {pricingEntries.map(([k, v]) => (
                      <div key={k} className="flex justify-between gap-2">
                        <dt className="capitalize text-slate-400">{k.replace(/_/g, " ")}</dt>
                        <dd className="max-w-[14rem] truncate font-medium text-indigo-200" title={String(v)}>
                          {Array.isArray(v) ? v.join(", ") : String(v)}
                        </dd>
                      </div>
                    ))}
                  </dl>
                )}
              </div>
            </div>
          )}

          {/* Step-by-step Screenshot Viewer with Previous / Next Arrows */}
          {steps.length > 0 && currentStep && (
            <div className="rounded-2xl border border-slate-800 bg-slate-950/80 p-4">
              <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-800 pb-3">
                <div className="space-y-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="rounded-md bg-indigo-500/20 px-2 py-0.5 text-xs font-semibold text-indigo-300">
                      Step {activeStepIdx + 1} of {steps.length}
                    </span>
                    <span className="text-sm font-semibold text-white">
                      {currentStep.step_name}
                    </span>
                    <StepStatusBadge status={currentStep.status} />
                    {currentStep.verified && (
                      <span className="rounded-full bg-emerald-500/10 px-2 py-0.5 text-[11px] text-emerald-300 ring-1 ring-emerald-500/30">
                        Verified
                      </span>
                    )}
                  </div>
                  <p className="text-xs text-slate-400">
                    {currentStep.message || currentStep.verification_detail}
                  </p>
                </div>

                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    onClick={() => setActiveStepIdx((i) => Math.max(0, i - 1))}
                    disabled={activeStepIdx === 0}
                    className="inline-flex items-center gap-1 rounded-lg border border-slate-700 bg-slate-900 px-3 py-1.5 text-xs font-medium text-slate-200 hover:border-indigo-500 disabled:cursor-not-allowed disabled:opacity-40"
                    aria-label="Previous step"
                  >
                    <ChevronLeft className="h-4 w-4" />
                    Previous
                  </button>
                  <button
                    type="button"
                    onClick={() => setActiveStepIdx((i) => Math.min(steps.length - 1, i + 1))}
                    disabled={activeStepIdx >= steps.length - 1}
                    className="inline-flex items-center gap-1 rounded-lg border border-slate-700 bg-slate-900 px-3 py-1.5 text-xs font-medium text-slate-200 hover:border-indigo-500 disabled:cursor-not-allowed disabled:opacity-40"
                    aria-label="Next step"
                  >
                    Next
                    <ChevronRight className="h-4 w-4" />
                  </button>
                  {currentStep.screenshot_url && (
                    <a
                      href={resolveApiUrl(`${currentStep.screenshot_url}?download=true`)}
                      download
                      className="inline-flex items-center gap-1 rounded-lg bg-indigo-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-indigo-500"
                    >
                      <Download className="h-3.5 w-3.5" />
                      PNG
                    </a>
                  )}
                </div>
              </div>

              {/* Step selector pills */}
              <div className="mt-3 flex flex-wrap gap-1.5">
                {steps.map((s, idx) => (
                  <button
                    key={s.step_index}
                    type="button"
                    onClick={() => setActiveStepIdx(idx)}
                    className={`rounded-lg px-2.5 py-1 text-xs font-medium transition ${
                      idx === activeStepIdx
                        ? "bg-indigo-600 text-white"
                        : s.status === "failed"
                        ? "border border-rose-500/40 bg-rose-950/40 text-rose-200"
                        : "border border-slate-800 bg-slate-900 text-slate-300 hover:border-slate-600"
                    }`}
                  >
                    {s.step_index}. {s.step_name}
                  </button>
                ))}
              </div>

              {/* Screenshot image & verification detail */}
              <div className="mt-4">
                {currentStep.screenshot_url ? (
                  <div className="overflow-hidden rounded-xl border border-slate-800 bg-slate-900">
                    <img
                      src={resolveApiUrl(currentStep.screenshot_url)}
                      alt={`Step ${currentStep.step_index}: ${currentStep.step_name}`}
                      className="mx-auto max-h-[540px] w-full object-contain"
                    />
                  </div>
                ) : (
                  <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-6 text-center text-xs text-slate-400">
                    No screenshot captured for this step.
                  </div>
                )}

                {currentStep.verification_detail && (
                  <p className="mt-2 break-all font-mono text-[11px] text-slate-400">
                    {currentStep.verification_detail}
                  </p>
                )}
              </div>
            </div>
          )}
        </div>
      )}
    </section>
  );
}
