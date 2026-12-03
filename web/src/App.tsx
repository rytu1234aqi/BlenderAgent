import { useCallback, useEffect, useRef, useState } from "react";
import { AlertCircle, X } from "lucide-react";
import { useWorkbench } from "./hooks/useWorkbench";
import { ResizableLayout } from "./components/ResizableLayout";
import { Header } from "./components/Header";
import { AssetPanel } from "./components/AssetPanel";
import { Viewport } from "./components/Viewport";
import { TrustRail } from "./components/TrustRail";
import { Composer, type ComposerHandle } from "./components/Composer";
import { candidatesOf, type TargetSelection } from "./components/PlanReviewPanel";
import { WorkflowPanel, type WorkflowTab } from "./components/WorkflowPanel";
import { bridgeStatus, importBridgeSnapshot, reconnectBridge } from "./lib/api";
import type { BridgeStatus, PlanResolution, SceneInfo } from "../shared/types";

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : "本地服务请求失败，请检查运行事件。";
}

export default function App() {
  const { snapshot, connected, plan, resolve, execute, openRun, reset, addAsset } = useWorkbench();
  const [selectedAsset, setSelectedAsset] = useState<string | null>(null);
  const [mode, setMode] = useState<"source" | "verified">("source");
  const [tab, setTab] = useState<WorkflowTab>("plan");
  const [error, setError] = useState<string | null>(null);
  const [bridge, setBridge] = useState<BridgeStatus | null>(null);
  const [reconnecting, setReconnecting] = useState(false);
  const [importing, setImporting] = useState(false);
  const [previousScene, setPreviousScene] = useState<{ assetId: string; scene: SceneInfo } | null>(null);
  const [pickedPart, setPickedPart] = useState<string | null>(null);
  const [pickedTarget, setPickedTarget] = useState<TargetSelection | null>(null);
  const composer = useRef<ComposerHandle>(null);

  useEffect(() => {
    let active = true;
    void bridgeStatus().then((status) => status.state === "unknown" ? reconnectBridge() : status).then((status) => {
      if (active) setBridge((current) => current ?? status);
    }).catch(() => {});
    return () => { active = false; };
  }, []);

  useEffect(() => {
    if (snapshot.status.assetId && snapshot.assets.some((asset) => asset.id === snapshot.status.assetId)) {
      setSelectedAsset(snapshot.status.assetId);
      return;
    }
    setSelectedAsset((current) => snapshot.assets.some((asset) => asset.id === current) ? current : snapshot.assets[0]?.id ?? null);
  }, [snapshot.assets, snapshot.status.assetId]);

  const pendingPlan = snapshot.plan?.status === "NEEDS_CONFIRMATION" &&
    snapshot.plan.error?.code === "TARGET_AMBIGUOUS" ? snapshot.plan : null;
  const comparisonScene = pendingPlan && previousScene?.assetId === pendingPlan.assetId &&
    selectedAsset === pendingPlan.assetId ? previousScene.scene : null;

  useEffect(() => {
    const run = snapshot.currentRun;
    if (run?.verified && snapshot.scene?.runId === run.runId) {
      setPreviousScene({ assetId: run.assetId, scene: snapshot.scene });
    }
  }, [snapshot.currentRun, snapshot.scene]);

  useEffect(() => {
    if (snapshot.scene) setMode("verified");
    else if (["PLANNING", "EXECUTING", "FAILED"].includes(snapshot.status.phase)) setMode("source");
  }, [snapshot.scene, snapshot.status.phase]);

  const selectAsset = async (assetId: string) => {
    if (assetId === selectedAsset || snapshot.status.busy) return;
    setError(null);
    try {
      if (snapshot.plan || snapshot.currentRun || snapshot.entries.length) await reset();
      setSelectedAsset(assetId);
      setMode("source");
      setTab("plan");
    } catch (cause) {
      setError(errorMessage(cause));
    }
  };

  const submitPlan = async (assetId: string, instruction: string) => {
    setError(null);
    setMode("source");
    setTab("plan");
    try { await plan(assetId, instruction); } catch (cause) { setError(errorMessage(cause)); }
  };

  const resolveCurrent = async (resolution: PlanResolution) => {
    if (!snapshot.plan) return;
    setError(null);
    setTab("plan");
    try { await resolve(snapshot.plan, resolution); } catch (cause) { setError(errorMessage(cause)); }
  };

  const executeCurrent = async () => {
    if (!snapshot.plan) return;
    setError(null);
    try {
      const run = await execute(snapshot.plan);
      if (run.verified) {
        setMode("verified");
        setTab("evidence");
      }
    } catch (cause) {
      setError(errorMessage(cause));
      setTab("events");
    }
  };

  const selectRun = async (runId: string) => {
    setError(null);
    try {
      const run = await openRun(runId);
      setSelectedAsset(run.assetId);
      setMode(run.verified ? "verified" : "source");
      setTab("evidence");
    } catch (cause) { setError(errorMessage(cause)); }
  };

  const resetCurrent = useCallback(async () => {
    setError(null);
    setMode("source");
    setTab("plan");
    try { await reset(); } catch (cause) { setError(errorMessage(cause)); }
  }, [reset]);

  const reconnect = async () => {
    setReconnecting(true);
    try {
      setBridge(await reconnectBridge());
    } catch (cause) {
      setBridge((current) => ({ state: "error", url: current?.url ?? "", error: errorMessage(cause) }));
    } finally {
      setReconnecting(false);
    }
  };

  const importSnapshot = async () => {
    setError(null);
    setImporting(true);
    try {
      const { asset: imported } = await importBridgeSnapshot();
      addAsset(imported);
      await selectAsset(imported.id);
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setImporting(false);
    }
  };

  const matchingTargets = pendingPlan && pickedPart && comparisonScene
    ? candidatesOf(pendingPlan).filter((candidate) => candidate.name === pickedPart)
    : [];
  const canAssociate = matchingTargets.length === 1;
  const associateTarget = () => {
    if (!pendingPlan || !canAssociate) return;
    setPickedTarget({ planId: pendingPlan.planId, sha256: pendingPlan.sha256, targetId: matchingTargets[0].object_id });
    setTab("plan");
  };

  const asset = snapshot.assets.find((item) => item.id === selectedAsset) ?? null;
  const busy = snapshot.status.busy || importing;
  const bridgeConnected = bridge?.state === "connected";
  const scene = snapshot.scene ?? comparisonScene;

  return (
    <div className="flex h-full min-h-0 flex-col">
      <Header status={snapshot.status} connected={connected} onReset={() => void resetCurrent()} bridge={bridge} reconnecting={reconnecting} onReconnect={() => void reconnect()} />
      {error ? (
        <div role="alert" className="absolute left-1/2 top-16 z-50 flex w-[min(680px,calc(100%-32px))] -translate-x-1/2 items-start gap-2 rounded border border-[#e1746b]/40 bg-[#2b1d20] px-3 py-2.5 shadow-2xl">
          <AlertCircle className="mt-0.5 h-4 w-4 shrink-0 text-[#e1746b]" />
          <p className="flex-1 text-[11.5px] leading-relaxed text-[#efb1aa]">{error}</p>
          <button type="button" aria-label="关闭错误提示" onClick={() => setError(null)} className="text-[#c98680] hover:text-white"><X className="h-4 w-4" /></button>
        </div>
      ) : null}
      <div className="min-h-0 flex-1">
        <ResizableLayout
          left={
            <AssetPanel
              assets={snapshot.assets}
              runs={snapshot.runs}
              selectedAsset={selectedAsset}
              activeRun={snapshot.currentRun?.runId ?? null}
              busy={busy}
              bridgeConnected={bridgeConnected}
              importing={importing}
              onImport={() => void importSnapshot()}
              onSelectAsset={(assetId) => void selectAsset(assetId)}
              onSelectRun={(runId) => void selectRun(runId)}
            />
          }
          center={
            <div className="flex h-full min-h-0 min-w-0 flex-1 flex-col">
              <Viewport
                asset={asset}
                scene={scene}
                mode={scene ? mode : "source"}
                onModeChange={setMode}
                busy={busy}
                canAssociate={canAssociate}
                onPickName={setPickedPart}
                onFillName={(name) => {
                  if (!composer.current?.insertPartName(name)) setError("指令空间不足，请缩短文本后再填入部件名。");
                }}
                onAssociate={associateTarget}
              />
              <TrustRail phase={snapshot.status.phase} />
              <Composer
                ref={composer}
                assets={snapshot.assets}
                selectedAsset={selectedAsset}
                planner={snapshot.status.planner}
                busy={busy}
                onSelectAsset={(assetId) => void selectAsset(assetId)}
                onSubmit={submitPlan}
              />
            </div>
          }
          right={
            <WorkflowPanel
              tab={tab}
              onTabChange={setTab}
              phase={snapshot.status.phase}
              plan={snapshot.plan}
              run={snapshot.currentRun}
              entries={snapshot.entries}
              busy={busy}
              bridgeConnected={bridgeConnected}
              pickedTarget={pickedTarget}
              onResolve={resolveCurrent}
              onExecute={executeCurrent}
            />
          }
        />
      </div>
    </div>
  );
}
