import copy
import json
import os
import shutil
import sys
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any


CONFIG_VERSION_KEY = "config_version"
# 本进程能迁移到的最高版本。config.default.json 模板的 config_version 可能更新，
# 迁移时取 max(CURRENT_CONFIG_VERSION, 模板版本)——此处只声明本迁移器
# 实际支持的版本，不需要每次升模板就改这里。
CURRENT_CONFIG_VERSION = 3
DEFAULT_TEMPLATE_NAME = "config.default.json"


VERSION_COMMENTS = {}


def deep_merge(new_template: dict, old_config: dict, prefix: str = "") -> dict:
    """递归合并：以新版模板为骨架，保留旧配置里的用户自定义值。"""
    result = new_template.copy()
    protected_keys = {CONFIG_VERSION_KEY, "Others.version_name", "Others.project_name"}
    for key, old_value in old_config.items():
        key = str(key)
        full_key = f"{prefix}.{key}" if prefix else key
        if key.startswith("_comment"):
            continue
        if full_key in protected_keys:
            continue
        if key in result:
            new_value = result[key]
            if isinstance(old_value, dict) and isinstance(new_value, dict):
                result[key] = deep_merge(new_value, old_value, full_key)
            elif isinstance(new_value, list) and isinstance(old_value, list):
                # 保留用户列表（含空列表）；不要用 `if old_value` 把 [] 当成无值
                result[key] = old_value
            elif old_value is None and new_value is not None:
                continue
            else:
                result[key] = old_value
        else:
            result[key] = old_value
    return result


def _is_empty_provider_list(value: Any) -> bool:
    if not isinstance(value, list) or not value:
        return True
    for item in value:
        if not isinstance(item, dict):
            continue
        provider_id = str(item.get("id", "") or "").strip()
        base_url = str(item.get("base_url", "") or "").strip()
        keys = item.get("keys", [])
        models = item.get("models", [])
        has_keys = isinstance(keys, list) and any(str(x).strip() for x in keys)
        has_models = isinstance(models, list) and any(
            (str(m).strip() if isinstance(m, str) else str((m or {}).get("name", "") or (m or {}).get("model", "")).strip())
            for m in models
        )
        if provider_id and base_url and has_keys and has_models:
            return False
    return True


def _normalize_keys(value: Any) -> list[str]:
    if isinstance(value, str):
        return [x.strip() for x in value.splitlines() if x.strip()]
    if isinstance(value, list):
        return [str(x).strip() for x in value if str(x).strip()]
    return []


def migrate_v14_llm_config(config: dict) -> bool:
    """把 v1.4 的 Others.llm_endpoints 自动转换成 v1.5 提供商结构。"""
    if not isinstance(config, dict):
        return False
    others = config.get("Others")
    if not isinstance(others, dict):
        return False

    changed = False
    endpoints = others.get("llm_endpoints", [])
    providers = others.get("llm_providers", [])
    if isinstance(endpoints, list) and endpoints and _is_empty_provider_list(providers):
        grouped: dict[tuple[str, tuple[str, ...]], dict] = {}
        order: list[tuple[str, tuple[str, ...]]] = []
        for ep in endpoints:
            if not isinstance(ep, dict):
                continue
            base_url = str(ep.get("base_url", "") or "").strip()
            model = str(ep.get("model", "") or "").strip()
            keys = _normalize_keys(ep.get("keys", []))
            if not base_url or not model or not keys:
                continue
            key = (base_url, tuple(keys))
            if key not in grouped:
                provider_id = f"provider{len(order) + 1}"
                grouped[key] = {"id": provider_id, "base_url": base_url, "keys": keys, "models": [], "detected_models": []}
                order.append(key)
            try:
                timeout = int(float(ep.get("timeout_seconds", others.get("api_request_timeout_seconds", 60)) or 60))
            except (TypeError, ValueError):
                try:
                    timeout = int(float(others.get("api_request_timeout_seconds", 60) or 60))
                except (TypeError, ValueError):
                    timeout = 60
            grouped[key]["models"].append({
                "name": model,
                "enabled": True,
                "supports_multimodal": bool(ep.get("supports_multimodal", False)),
                "timeout_seconds": max(1, timeout),
            })
        new_providers = [grouped[key] for key in order]
        if new_providers:
            others["llm_providers"] = new_providers
            others["llm_rotation"] = [
                {"provider_id": provider["id"], "model": model["name"]}
                for provider in new_providers
                for model in provider.get("models", [])
            ]
            changed = True

    prompt = str(others.get("personality_prompt", "") or "")
    presets = others.get("personality_presets", [])
    if prompt and (not isinstance(presets, list) or not presets):
        others["personality_presets"] = [{"id": "default", "name": "默认", "prompt": prompt}]
        others["active_personality_preset"] = "default"
        changed = True

    return changed


def collect_keys(d: dict, prefix: str = "") -> set[str]:
    keys = set()
    for k, v in d.items():
        if str(k).startswith("_comment"):
            continue
        full = f"{prefix}.{k}" if prefix else str(k)
        keys.add(full)
        if isinstance(v, dict):
            keys |= collect_keys(v, full)
    return keys


def load_json(path: Path) -> dict:
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    return data if isinstance(data, dict) else {}


def write_json(path: Path, data: dict) -> None:
    """同目录临时文件 + os.replace，避免迁移中断留下半截 config。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=4)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except Exception:
            pass


def get_program_version(data: dict) -> str:
    others = data.get("Others", {}) if isinstance(data, dict) else {}
    if isinstance(others, dict):
        return str(others.get("version_name", "") or "").strip()
    return ""


def get_config_version(data: dict) -> int:
    if not isinstance(data, dict):
        return 0
    try:
        return int(data.get(CONFIG_VERSION_KEY, 0) or 0)
    except (TypeError, ValueError):
        return 0


def looks_like_v14_config(data: dict) -> bool:
    others = data.get("Others", {}) if isinstance(data, dict) else {}
    if not isinstance(others, dict):
        return False
    if get_config_version(data) > 0:
        return False
    endpoints = others.get("llm_endpoints", [])
    providers = others.get("llm_providers", [])
    return isinstance(endpoints, list) and bool(endpoints) and _is_empty_provider_list(providers)


_OLD_GROUP_JOIN_WELCOME = (
    " 加入{bot_name}的大家庭，{bot_name}是你最可爱的好朋友\n"
    "经常@{bot_name} 看看{bot_name}又学会做什么新事情啦~o((>ω< ))o\n"
    "祝你在{bot_name}的大家庭里生活愉快！♪(≧∀≦)ゞ☆"
)


def upgrade_group_join_welcome(config: dict, template: dict) -> bool:
    """只把未自定义的旧默认欢迎语升级为支持 {at} 的新版默认文案。"""
    others = config.get("Others") if isinstance(config, dict) else None
    template_others = template.get("Others") if isinstance(template, dict) else None
    if not isinstance(others, dict) or not isinstance(template_others, dict):
        return False
    current = others.get("group_join_welcome_text")
    new_default = template_others.get("group_join_welcome_text")
    if not isinstance(current, str) or not isinstance(new_default, str):
        return False
    if current.strip() != _OLD_GROUP_JOIN_WELCOME.strip() or current == new_default:
        return False
    others["group_join_welcome_text"] = new_default
    return True


def sync_personality_prompt_to_presets(config: dict) -> bool:
    others = config.get("Others") if isinstance(config, dict) else None
    if not isinstance(others, dict):
        return False
    prompt = str(others.get("personality_prompt", "") or "")
    if not prompt:
        return False
    presets = others.get("personality_presets", [])
    changed = False
    if not isinstance(presets, list) or not presets:
        others["personality_presets"] = [{"id": "default", "name": "默认", "prompt": prompt}]
        others["active_personality_preset"] = "default"
        return True
    active = str(others.get("active_personality_preset", "") or "default")
    target = None
    for item in presets:
        if isinstance(item, dict) and str(item.get("id", "") or "") == active:
            target = item
            break
    if target is None:
        target = next((item for item in presets if isinstance(item, dict)), None)
    if isinstance(target, dict) and target.get("prompt") != prompt:
        target["prompt"] = prompt
        changed = True
    if not others.get("active_personality_preset") and isinstance(target, dict):
        others["active_personality_preset"] = str(target.get("id", "default") or "default")
        changed = True
    return changed


_PROACTIVE_V8_UPGRADES: tuple[tuple[tuple[str, ...], Any, Any], ...] = (
    (("ProactiveReply", "group", "trigger_probability"), 0.3, 0.25),
    (("ProactiveReply", "group", "check_interval_seconds"), 60, 180),
    (("ProactiveReply", "group", "idle_threshold_seconds"), 900, 1800),
    (("ProactiveReply", "group", "min_interval_between_proactive_seconds"), 1800, 3600),
    (("ProactiveReply", "private", "trigger_probability"), 0.1, 0.2),
    (("ProactiveReply", "private", "check_interval_seconds"), 120, 180),
    (("ProactiveReply", "private", "idle_threshold_seconds"), 43200, 7200),
    (("ProactiveReply", "private", "min_interval_between_proactive_seconds"), 86400, 10800),
    (("ProactiveReply", "group", "observation", "trigger_probability"), 0.5, 0.35),
    (("ProactiveReply", "private", "observation", "trigger_probability"), 0.5, 0.35),
    (("ProactiveReply", "private", "observation", "enabled"), True, False),
)

_PROACTIVE_V9_UPGRADES: tuple[tuple[tuple[str, ...], tuple[Any, ...], Any], ...] = (
    (("ProactiveReply", "group", "max_contacts_per_day"), (6,), 0),
    (("ProactiveReply", "private", "max_contacts_per_day"), (6, 4), 0),
)


def _match_old_default(current: Any, expected: Any) -> bool:
    if isinstance(expected, bool):
        return type(current) is bool and current is expected
    return type(current) in (int, float) and current == expected


def _deep_get_opt(root: Any, path: tuple[str, ...]) -> tuple[bool, Any]:
    cur = root
    for part in path:
        if not isinstance(cur, dict) or part not in cur:
            return False, None
        cur = cur[part]
    return True, cur


def _apply_default_upgrades(config: dict, template: dict,
                            upgrades: tuple[tuple[tuple[str, ...], Any, Any], ...]) -> bool:
    changed = False
    for path, old_defaults, fallback_new in upgrades:
        has_cur, cur_val = _deep_get_opt(config, path)
        expected = old_defaults if isinstance(old_defaults, tuple) else (old_defaults,)
        if not has_cur or not any(_match_old_default(cur_val, item) for item in expected):
            continue
        has_tpl, tpl_val = _deep_get_opt(template, path)
        target_val = tpl_val if has_tpl else fallback_new
        if not _match_old_default(cur_val, target_val):
            parent = config
            for part in path[:-1]:
                parent = parent[part]
            parent[path[-1]] = target_val
            changed = True
    return changed


_ROLE_LIFE_FLAT_KEYS = frozenset({
    "enabled", "plan_enabled", "activity_enabled", "sleep_enabled",
    "diary_enabled", "dream_enabled", "mood_tone_enabled", "env_awareness_enabled",
    "maintenance_enabled", "maintenance_interval_seconds", "timezone",
    "sleep_start", "sleep_hours", "diary_time", "activities_per_day",
    "retention_days", "model_override", "preference",
})


def _is_pure_legacy_role_life(section: Any) -> bool:
    return (
        isinstance(section, dict)
        and isinstance(section.get("roles"), dict)
        and not any(k in _ROLE_LIFE_FLAT_KEYS for k in section)
    )


def _clean_role_life_section(config: dict, original_role_life: Any = None) -> bool:
    """保持纯旧版 roles 兼容，同时彻底剥离混入新版扁平 RoleLife 的 _comment / roles 脏键。"""
    changed = False
    if _is_pure_legacy_role_life(original_role_life):
        config["RoleLife"] = copy.deepcopy(original_role_life)
    role_life = config.get("RoleLife")
    if isinstance(role_life, dict):
        if any(k in _ROLE_LIFE_FLAT_KEYS for k in role_life):
            for dead in [k for k in list(role_life.keys()) if k in ("roles", "role_daily_limit", "weather_city") or str(k).startswith("_comment")]:
                role_life.pop(dead, None)
                changed = True
        elif isinstance(role_life.get("roles"), dict):
            for role_map in role_life["roles"].values():
                if isinstance(role_map, dict):
                    for rcfg in role_map.values():
                        if isinstance(rcfg, dict):
                            for dead in ("role_daily_limit", "weather_city"):
                                if dead in rcfg:
                                    rcfg.pop(dead, None)
                                    changed = True
    return changed


def upgrade_proactive_and_role_life_config(
    config: dict, template: dict, *, from_version: int = 0, original_role_life: Any = None
) -> bool:
    """清理已废除的主动回复/角色生活字段，并在低于目标版本升级时更新未自定义的旧默认值。"""
    if not isinstance(config, dict):
        return False
    changed = False

    proactive = config.get("ProactiveReply")
    if isinstance(proactive, dict):
        for dead in ("max_account_background_calls_per_day", "legacy_account_id"):
            if dead in proactive:
                proactive.pop(dead, None)
                changed = True
        for kind in ("group", "private"):
            sec = proactive.get(kind)
            if isinstance(sec, dict):
                if "max_background_calls_per_day" in sec:
                    sec.pop("max_background_calls_per_day", None)
                    changed = True
                obs = sec.get("observation")
                if isinstance(obs, dict):
                    for dead in ("window_seconds", "max_continuation_rounds"):
                        if dead in obs:
                            obs.pop(dead, None)
                            changed = True

    if _clean_role_life_section(config, original_role_life=original_role_life):
        changed = True

    if from_version < 8 and _apply_default_upgrades(config, template, _PROACTIVE_V8_UPGRADES):
        changed = True
    if from_version < 9 and _apply_default_upgrades(config, template, _PROACTIVE_V9_UPGRADES):
        changed = True

    return changed


def default_template_path_for(config_path: Path) -> Path:
    local_template = config_path.resolve().parent / DEFAULT_TEMPLATE_NAME
    if local_template.exists():
        return local_template
    return Path(__file__).resolve().parent / DEFAULT_TEMPLATE_NAME


def migrate_command_prefixes(merged: dict, original: dict | None = None) -> bool:
    """将旧版单值 Others.reminder 迁移到 Others.command_prefixes，同时保留显式空列表。"""
    if not isinstance(merged, dict):
        return False
    others = merged.get("Others")
    if not isinstance(others, dict):
        return False
    from bot.command_prefix import (
        normalize_command_prefixes,
        primary_command_prefix,
        resolve_command_prefixes,
    )

    orig_others = original.get("Others") if isinstance(original, dict) else None
    orig_has_prefixes = isinstance(orig_others, dict) and "command_prefixes" in orig_others and orig_others["command_prefixes"] is not None
    orig_has_reminder = isinstance(orig_others, dict) and "reminder" in orig_others and orig_others["reminder"] is not None

    if orig_has_prefixes:
        target_prefixes = normalize_command_prefixes(orig_others["command_prefixes"])
    elif orig_has_reminder:
        target_prefixes = normalize_command_prefixes(orig_others["reminder"])
    else:
        target_prefixes = resolve_command_prefixes(others, default="/")

    target_reminder = primary_command_prefix(target_prefixes)
    changed = False
    if others.get("command_prefixes") != target_prefixes:
        others["command_prefixes"] = target_prefixes
        changed = True
    if others.get("reminder") != target_reminder:
        others["reminder"] = target_reminder
        changed = True
    return changed


def ensure_config_up_to_date(config_path: str = "config.json", template_path: str | None = None,
                             backup_dir: str | None = None) -> bool:
    """启动时自动补齐旧 config.json 缺失字段，并写回最新配置版本号。

    返回 True 表示配置文件被修改；False 表示无需迁移或迁移失败。
    迁移原则：新版模板提供结构、注释和默认值；用户已有配置优先保留。
    """
    config_file = Path(config_path)
    template_file = Path(template_path) if template_path else default_template_path_for(config_file)

    if not config_file.exists():
        if template_file.exists():
            shutil.copy2(template_file, config_file)
            print(f"[配置升级] 未找到 config.json，已从默认模板创建: {config_file}")
            return True
        return False

    if not template_file.exists():
        print(f"[配置升级] 未找到默认配置模板，跳过自动补齐: {template_file}")
        return False

    try:
        current = load_json(config_file)
        template = load_json(template_file)
    except Exception as e:
        print(f"[配置升级] 读取配置失败，跳过自动补齐: {e}")
        return False

    template_config_version = get_config_version(template) or CURRENT_CONFIG_VERSION
    current_config_version = get_config_version(current)
    template_program_version = get_program_version(template)
    current_program_version = get_program_version(current)

    # 先迁移旧版 split_reply_quote.default_enabled，再执行 deep_merge，避免被模板默认值 true 覆盖
    quote_migrated = False
    legacy_quote = current.get("split_reply_quote")
    legacy_fs = current.get("FeatureSwitches")
    if (
        isinstance(legacy_quote, dict)
        and "default_enabled" in legacy_quote
        and not (isinstance(legacy_fs, dict) and "split_reply_quote" in legacy_fs)
    ):
        migrated_val = bool(legacy_quote.get("default_enabled"))
        merged = deep_merge(template, current)
        merged.setdefault("FeatureSwitches", {})["split_reply_quote"] = migrated_val
        quote_migrated = True
    else:
        merged = deep_merge(template, current)
    prefix_migrated = migrate_command_prefixes(merged, current)
    provider_migrated = migrate_v14_llm_config(merged)
    personality_migrated = sync_personality_prompt_to_presets(merged)
    welcome_migrated = upgrade_group_join_welcome(merged, template)
    proactive_life_migrated = upgrade_proactive_and_role_life_config(
        merged, template, from_version=current_config_version,
        original_role_life=current.get("RoleLife"),
    )
    merged[CONFIG_VERSION_KEY] = max(current_config_version, template_config_version, CURRENT_CONFIG_VERSION)
    # deep_merge 会保护 Others.version_name，升级时需显式同步到模板程序版本。
    program_version_changed = False
    if template_program_version:
        others = merged.get("Others")
        if not isinstance(others, dict):
            others = {}
            merged["Others"] = others
        if str(others.get("version_name", "") or "").strip() != template_program_version:
            others["version_name"] = template_program_version
            program_version_changed = True
    for key, value in VERSION_COMMENTS.items():
        merged.setdefault(key, value)

    current_keys = collect_keys(current)
    template_keys = collect_keys(template)
    if _is_pure_legacy_role_life(current.get("RoleLife")):
        template_keys = {k for k in template_keys if not (k == "RoleLife" or k.startswith("RoleLife."))}
    missing_keys = sorted(template_keys - current_keys)
    legacy_migrated = looks_like_v14_config(current)
    version_upgraded = current_config_version < merged[CONFIG_VERSION_KEY]

    if (
        not version_upgraded
        and not missing_keys
        and not prefix_migrated
        and not provider_migrated
        and not personality_migrated
        and not welcome_migrated
        and not proactive_life_migrated
        and not quote_migrated
        and not legacy_migrated
        and not program_version_changed
    ):
        return False

    try:
        backup_root = Path(backup_dir) if backup_dir else config_file.resolve().parent / "config_backup"
        backup_root.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        backup_path = backup_root / f"config-before-auto-upgrade_{timestamp}.json"
        shutil.copy2(config_file, backup_path)

        write_json(config_file, merged)
        version_text = f"{current_config_version or 'legacy'} -> {merged[CONFIG_VERSION_KEY]}"
        program_text = f"，程序版本 {current_program_version or 'unknown'} -> {template_program_version}" if template_program_version and current_program_version != template_program_version else ""
        print(
            f"[配置升级] 已自动迁移/补齐 config.json，配置版本 {version_text}{program_text}，"
            f"新增字段 {len(missing_keys)} 个，备份: {backup_path}"
        )
        return True
    except Exception as e:
        print(f"[配置升级] 写回配置失败: {e}")
        return False


def migrate(old_path: str, new_path: str, backup_dir: str, *, remove_old: bool = False):
    old_file = Path(old_path)
    new_file = Path(new_path)
    backup = Path(backup_dir)

    if not old_file.exists():
        print(f"[错误] 找不到老配置文件: {old_path}")
        raise FileNotFoundError(old_path)

    if not new_file.exists():
        print(f"[错误] 找不到新配置模板: {new_path}")
        raise FileNotFoundError(new_path)

    old_config = load_json(old_file)
    new_template = load_json(new_file)
    merged = deep_merge(new_template, old_config)
    migrate_command_prefixes(merged, old_config)
    migrate_v14_llm_config(merged)
    sync_personality_prompt_to_presets(merged)
    old_version = get_config_version(old_config)
    upgrade_proactive_and_role_life_config(
        merged, new_template, from_version=old_version,
        original_role_life=old_config.get("RoleLife"),
    )
    merged[CONFIG_VERSION_KEY] = max(
        old_version, get_config_version(new_template) or CURRENT_CONFIG_VERSION, CURRENT_CONFIG_VERSION
    )
    # 与 ensure_config_up_to_date 一致：程序版本号以新模板为准
    template_program_version = get_program_version(new_template)
    if template_program_version:
        others = merged.get("Others")
        if not isinstance(others, dict):
            others = {}
            merged["Others"] = others
        others["version_name"] = template_program_version
    for key, value in VERSION_COMMENTS.items():
        merged.setdefault(key, value)

    backup.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")

    old_backup_name = f"config-old_{timestamp}.json"
    new_backup_name = f"config-new_{timestamp}.json"

    shutil.copy2(old_file, backup / old_backup_name)
    shutil.copy2(new_file, backup / new_backup_name)

    print(f"[备份] 老配置 -> {backup / old_backup_name}")
    print(f"[备份] 新模板 -> {backup / new_backup_name}")

    write_json(new_file, merged)
    print(f"[完成] 合并后的配置已写入: {new_path}")

    latest_backup_path = backup / "config-old_latest.json"
    shutil.copy2(old_file, latest_backup_path)
    if remove_old:
        try:
            old_file.unlink()
        except Exception:
            pass
        print(f"[移动] 老配置文件已移至: {latest_backup_path}")
    else:
        print(f"[保留] 老配置文件已备份到: {latest_backup_path}")

    print("\n--- 合并统计 ---")
    old_keys = collect_keys(old_config)
    new_keys = collect_keys(new_template)
    migrated = old_keys & new_keys
    added = new_keys - old_keys
    removed = old_keys - new_keys

    print(f"从老配置迁移的字段数: {len(migrated)}")
    print(f"新配置新增的字段数:   {len(added)} (使用新默认值)")
    if removed:
        print(f"老配置有但新版已移除: {len(removed)}")
        for k in sorted(removed):
            print(f"  - {k}")


if __name__ == "__main__":
    script_dir = Path(__file__).parent
    old_path = str(script_dir / "config-old.json")
    new_path = str(script_dir / "config.json")
    backup_dir = str(script_dir / "config_backup")

    if len(sys.argv) > 1:
        if sys.argv[1] in {"--auto", "auto"}:
            target = sys.argv[2] if len(sys.argv) > 2 else new_path
            ensure_config_up_to_date(target)
            sys.exit(0)
        old_path = sys.argv[1]
    if len(sys.argv) > 2:
        new_path = sys.argv[2]
    if len(sys.argv) > 3:
        backup_dir = sys.argv[3]

    migrate(old_path, new_path, backup_dir)
