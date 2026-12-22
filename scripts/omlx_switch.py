"""Prepare one confirmed local oMLX model without clearing the server's model pool."""
from __future__ import annotations

import time
import urllib.error
from pathlib import Path
from urllib.parse import quote, urlsplit

from media_inputs import local_url
from workflow_io import read_json, write_json


STATE = "model_stage_state.json"


def stage_config(run, stage):
    return run.get("composite_asr", {}) if stage == "composite_asr" else run["stages"].get(stage, {})


def recent_stages(root, run):
    path = root / STATE
    if not path.is_file():
        return []
    record = read_json(path)
    if record.get("profile_sha256") != run["profile_sha256"]:
        return []
    stages = [record.get("stage"), *record.get("other_servers", [])]
    return [s for s in stages if s in ("asr", "composite_asr", "translate", "qc") and stage_config(run, s)]


def remember(root: Path, run: dict, stage: str) -> None:
    """Keep the last stage per local server, without writing server URLs or credentials."""
    base = stage_config(run, stage).get("base_url", "").rstrip("/")
    if run.get("version") == 2 and run.get("confirmed") and local_url(base):
        others = [s for s in recent_stages(root, run)
                  if stage_config(run, s).get("base_url", "").rstrip("/") != base]
        write_json(root / STATE, {"profile_sha256": run["profile_sha256"], "stage": stage,
                                  "other_servers": others})


def last_stage(root, run, base_url=None):
    path = root / STATE
    if path.is_file():
        for stage in recent_stages(root, run):
            if not base_url or stage_config(run, stage).get("base_url", "").rstrip("/") == base_url.rstrip("/"):
                return stage
        return None
    # Older CLI projects may have already completed translation before a failed QC switch.
    report = root / "translate_stage.json"
    if report.is_file():
        data = read_json(report)
        cfg = stage_config(run, "translate")
        if (data.get("stage") == "translate" and data.get("status") in ("OK", "WARN")
                and (not base_url or cfg.get("base_url", "").rstrip("/") == base_url.rstrip("/"))
                and all(data.get("target", {}).get(k) == cfg.get(k) for k in ("model", "base_url", "backend"))
                and any(c.get("name") in ("chat_probe", "behavior_probe") and c.get("status") == "OK"
                        for c in data.get("checks", []))):
            return "translate"
    return None


def supported(target, listing):
    base = target["base_url"].rstrip("/")
    if not local_url(base) or urlsplit(base).path != "/v1":
        return False
    if target["backend"] not in {"omlx", "auto", "openai-compatible", "local-api", "local-asr-api"}:
        return False
    rows = listing.get("data")
    return isinstance(rows, list) and any(isinstance(row, dict) and row.get("id") == target["model"]
                                          and row.get("owned_by") == "omlx" for row in rows)


def physical(models, name):
    """Aliases and exposed profiles may share the same resident engine."""
    matches = [row for row in models if name in (row.get("id"), row.get("model_alias"))]
    if len(matches) != 1:
        return None
    mid = matches[0].get("source_model_id") or matches[0]["id"]
    rows = [row for row in models if row["id"] == mid]
    if (len(rows) != 1 or not isinstance(mid, str) or mid in ("", ".", "..") or "/" in mid
            or rows[0].get("distributed") or rows[0].get("is_helper")):
        return None
    return rows[0]


def prepare(request, target, previous, key, timeout, events):
    """The caller has validated both stages and matched the target against /v1/models."""
    base = target["base_url"].rstrip("/")
    deadline = time.monotonic() + timeout

    def remaining():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError("oMLX 切换超时，请检查排队任务、模型状态和可用内存后续跑。")
        return seconds

    def pause():
        time.sleep(min(1.0, remaining()))

    def status():
        data = request(base + "/models/status", api_key=key, timeout=remaining())
        rows = data.get("models")
        if not isinstance(rows, list) or not all(isinstance(r, dict) and r.get("id") for r in rows):
            raise ValueError("oMLX 模型状态不完整，已停止切换。")
        return rows

    def change(mid, action):
        url = base + "/models/" + quote(mid, safe="") + "/" + action
        result = request(url, method="POST", api_key=key, timeout=remaining())
        accepted = ("ok", "unloading") if action == "unload" else ("ok", "loading")
        if result.get("status") not in accepted or result.get("model_id") != mid:
            raise ValueError(f"oMLX 未确认 {action} 操作，请核对服务器状态。")
        events.append(action)

    old_name = ""
    if (previous and not previous.get("reuse_existing") and not previous.get("disabled")
            and previous.get("base_url", "").rstrip("/") == base):
        old_name = previous.get("model", "")
    try:
        rows = status()
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403, 404, 405):
            events.append("management_unavailable")
            return
        raise
    wanted = physical(rows, target["model"])
    if not wanted:
        events.append("unresolved_model")
        return
    mid = wanted["id"]
    released = None
    load_sent = False
    retried = False
    while True:
        wanted = physical(rows, target["model"])
        if (not wanted or wanted["id"] != mid or type(wanted.get("loaded")) is not bool
                or type(wanted.get("is_loading")) is not bool):
            raise ValueError("oMLX 目标模型映射或状态已变化，已停止切换。")
        if released:
            prior = physical(rows, released)
            if not prior or type(prior.get("loaded")) is not bool:
                raise ValueError("无法确认 oMLX 已释放上一个模型。")
            if prior["loaded"] or prior.get("is_loading"):
                pause()
                rows = status()
                continue
            events.append("released")
            released = None
            old_name = ""
        old = physical(rows, old_name) if old_name else None
        if wanted.get("is_loading") or (old and old.get("is_loading")):
            pause()
        elif old and old["id"] != mid and old.get("loaded") is True:
            if old.get("pinned") is not False or old.get("is_loading") is not False:
                events.append("protected_previous")
                old_name = ""
                continue
            # oMLX manual unload can abort in-flight requests. Require an idle server,
            # even when another client is using a different model.
            server = request(base.removesuffix("/v1") + "/api/status", api_key=key, timeout=remaining())
            counts = [server.get(k) for k in ("active_requests", "waiting_requests", "models_loading")]
            if (server.get("status") != "ok" or any(type(n) is not int or n < 0 for n in counts)
                    or not isinstance(server.get("loaded_models"), list)):
                raise ValueError("无法确认 oMLX 空闲，未发送卸载请求。")
            if any(counts) or old["id"] not in server["loaded_models"]:
                if "waiting_idle" not in events:
                    events.append("waiting_idle")
                pause()
            else:
                change(old["id"], "unload")
                released = old["id"]
        elif wanted["loaded"]:
            events.append("ready")
            return
        elif load_sent:
            pause()
        else:
            try:
                change(mid, "load")
                load_sent = True
            except urllib.error.HTTPError as exc:
                if retried or exc.code not in (409, 500, 503):
                    raise
                retried = True
                events.append(f"load_retry_{exc.code}")
                pause()
        rows = status()
