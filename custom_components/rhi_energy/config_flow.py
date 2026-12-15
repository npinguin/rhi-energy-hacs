"""Guided canonical configuration flow for Robotix Home Intelligence Energy."""
from __future__ import annotations

from typing import Any
from hashlib import sha256
import json
from .runtime.planner_providers import (
    available_selection_ids, provider_catalog, validate_planner_url,
    validate_provider_id, validate_primary_provider_id,
)

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from .const import DOMAIN, UX_OPTION
from .v2_configuration import canonical_configuration_rows
from .runtime.capability_service import EnergyCapabilityService
from .runtime.configuration_write import (
    confirmed_configuration_readback,
)


_FINANCE_KEYS = ("core_finance_forecast_publication", "core_finance_optimizer_tariffs",
                 "core_finance_forecast_site_id")
_FINANCE_DEFAULTS = dict(zip(_FINANCE_KEYS, (False, False, "")))


def _finance_handoff_values(options):
    return {key: options.get(key, default) for key, default in _FINANCE_DEFAULTS.items()}


def _finance_handoff_revision(entry_id, options):
    # A revision token for this exact scope, not a second stored revision.
    # Retain exact types and the distinction between absent and present keys.
    payload = [entry_id, {key: options[key] for key in _FINANCE_KEYS if key in options}]
    return sha256(json.dumps(payload, sort_keys=True, ensure_ascii=True,
                             allow_nan=False).encode()).hexdigest()


def _merge_finance_handoff(options, patch):
    if not isinstance(patch, dict) or set(patch) - set(_FINANCE_KEYS):
        raise ValueError("invalid_configuration")
    values = {**_finance_handoff_values(options), **patch}
    active, optimize, site = (values[key] for key in _FINANCE_KEYS)
    if (type(active) is not bool or type(optimize) is not bool or not isinstance(site, str)
            or len(site) > 128 or site != site.strip() or any(ord(char) < 32 or ord(char) == 127 for char in site)
            or ((active or optimize) and not site)):
        raise ValueError("invalid_configuration")
    # Keep absent default keys absent unless explicitly edited; preserve all
    # unrelated Config Entry options and do not manufacture a revision write.
    return {**options, **patch}


def _parse_finance_yaml(document, revision, *, scope_key="finance", allowed_keys=_FINANCE_KEYS,
                        stale_reason="stale_finance_configuration"):
    """Bounded, scope-only YAML. No HA secrets, includes, tags or aliases."""
    import yaml
    if not isinstance(document, str) or not 0 < len(document.encode("utf-8")) <= 8000:
        raise ValueError("invalid_configuration")

    class StrictLoader(yaml.SafeLoader):
        def construct_mapping(self, node, deep=False):
            seen = set()
            for key_node, _ in node.value:
                key = self.construct_object(key_node, deep=deep)
                if not isinstance(key, str) or key in seen:
                    raise ValueError("invalid_configuration")
                seen.add(key)
            return super().construct_mapping(node, deep=deep)

    try:
        if any(isinstance(token, (yaml.tokens.AnchorToken, yaml.tokens.AliasToken))
               for token in yaml.scan(document)):
            raise ValueError("invalid_configuration")
        value = yaml.load(document, Loader=StrictLoader)
    except (yaml.YAMLError, RecursionError, TypeError) as exc:
        raise ValueError("invalid_configuration") from exc
    if not isinstance(value, dict) or set(value) != {"revision", scope_key}:
        raise ValueError("invalid_configuration")
    if type(value["revision"]) is not str or value["revision"] != revision:
        raise ValueError(stale_reason)
    if not isinstance(value[scope_key], dict) or set(value[scope_key]) - set(allowed_keys):
        raise ValueError("invalid_configuration")
    return value[scope_key]


class RhiEnergyConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Create the single Energy module config entry."""

    # OptionsFlow presentation changed in E0.15.95/E0.15.96, but the persisted
    # config-entry schema did not. Keep VERSION 2 so existing entries never require
    # a migration handler for a UI-only change.
    VERSION = 2

    @staticmethod
    def async_get_options_flow(config_entry):
        return RhiEnergyOptionsFlow()

    async def async_step_user(self, user_input=None):
        if self._async_current_entries():
            return self.async_abort(reason="single_instance_allowed")
        if user_input is not None:
            return self.async_create_entry(
                title="Robotix Home Intelligence - Energy Module",
                data={},
            )
        return self.async_show_form(step_id="user", data_schema=vol.Schema({}))


class RhiEnergyOptionsFlow(config_entries.OptionsFlow):
    """Guided product configuration over Energy-owned canonical properties."""

    def _state(self) -> dict[str, Any]:
        return (
            (getattr(self, "hass", None).data.get(DOMAIN, {}) or {})
            .get(self.config_entry.entry_id, {})
        )

    def _interaction(self):
        return self._state().get("interaction")

    def _row_map(self) -> dict[str, dict[str, Any]]:
        state = self._state()
        runtime = state.get("runtime")
        store = state.get("store")
        if runtime is None or store is None:
            return {}
        return {
            str(row.get("property_id")): row
            for row in canonical_configuration_rows(runtime, store)
            if isinstance(row, dict) and row.get("property_id")
        }

    @staticmethod
    def _selector(row: dict[str, Any]):
        editor = str(row.get("editor") or "text")
        constraints = row.get("constraints") or {}
        choices = row.get("choices") or []
        if editor == "select":
            options = [
                SelectOptionDict(
                    value=str(choice.get("value")),
                    label=str(choice.get("label") or choice.get("value")),
                )
                for choice in choices
                if isinstance(choice, dict) and choice.get("value") is not None
            ]
            if not options:
                options = [
                    SelectOptionDict(value=str(value), label=str(value).replace("_", " ").title())
                    for value in (constraints.get("allowed") or [])
                ]
            return SelectSelector(
                SelectSelectorConfig(options=options, mode=SelectSelectorMode.DROPDOWN)
            )
        if editor in {"number", "slider"}:
            return NumberSelector(
                NumberSelectorConfig(
                    min=constraints.get("min"),
                    max=constraints.get("max"),
                    step=constraints.get("step"),
                    unit_of_measurement=row.get("unit"),
                )
            )
        return str

    def _form_schema(self, fields: dict[str, str]) -> vol.Schema:
        rows = self._row_map()
        schema: dict[Any, Any] = {}
        for field_name, property_id in fields.items():
            row = rows.get(property_id)
            if not EnergyCapabilityService.editable_definition(row):
                continue
            value = row.get("value")
            key = (
                vol.Optional(field_name, description={"suggested_value": value})
                if value not in (None, "")
                else vol.Optional(field_name)
            )
            schema[key] = self._selector(row)
        return vol.Schema(schema)

    def _local_fields(self, fields):
        rows = self._row_map()
        return {alias: pid for alias, pid in fields.items()
                if EnergyCapabilityService.editable_definition(rows.get(pid))}

    def _open_local_scope(self, step_id, fields):
        interaction = self._interaction()
        if interaction is None:
            raise RuntimeError("canonical_runtime_unavailable")
        fields = self._local_fields(fields)
        if not fields:
            raise ValueError("configuration_scope_unavailable")
        preview, _, _ = interaction.preview_local_configuration(list(fields.values()), {})
        self._local_interaction = interaction
        self._local_origin = step_id
        self._local_fields_open = fields
        self._local_revision = preview["revision"]
        self._local_preview = None

    def _preview_local_fields(self, user_input):
        interaction = self._interaction()
        fields = self._local_fields_open
        if interaction is None or interaction is not self._local_interaction:
            raise ValueError("stale_local_configuration")
        if not isinstance(user_input, dict) or set(user_input) - set(fields):
            raise ValueError("configuration_scope_invalid")
        patch = {fields[key]: value for key, value in user_input.items()}
        preview, _, _ = interaction.preview_local_configuration(
            list(fields.values()), patch, expected_revision=self._local_revision)
        self._local_preview = preview
        labels = {pid: alias for alias, pid in fields.items()}
        changes = {labels[pid]: row for pid, row in preview["changes"].items()}
        return self.async_show_form(step_id="local_configuration_review",
            data_schema=vol.Schema({vol.Required("confirm", default=False): bool}),
            description_placeholders={"changes": json.dumps(changes, ensure_ascii=False, indent=2)})

    async def _edit(self, *, step_id: str, fields: dict[str, str], user_input):
        schema = self._form_schema(fields)
        if not schema.schema:
            self._local_preview = None
            return self.async_abort(reason="canonical_configuration_unavailable")
        if user_input is not None:
            self._local_preview = None
        try:
            if user_input is None:
                self._open_local_scope(step_id, fields)
                rows = self._row_map()
                current = {alias: rows[pid]["value"] for alias, pid in self._local_fields_open.items()}
                return self.async_show_form(step_id=step_id, data_schema=schema,
                    description_placeholders={"current_values": json.dumps(current, ensure_ascii=False)})
            if (getattr(self, "_local_origin", None) != step_id
                    or self._local_fields(fields) != self._local_fields_open):
                raise ValueError("stale_local_configuration")
            return self._preview_local_fields(user_input)
        except RuntimeError:
            return self.async_abort(reason="canonical_configuration_unavailable")
        except (ValueError, TypeError) as exc:
            if str(exc) == "stale_local_configuration":
                return self.async_abort(reason="stale_local_configuration")
            return self.async_show_form(step_id=step_id, data_schema=schema,
                                        errors={"base": "invalid_configuration"})

    def _local_configuration_scopes(self):
        sections = ("pricing", "metering", "home", "battery", "solar", "grid", "ev_charging", "resilience")
        scopes = {section: (section.replace("_", " ").title(), self._local_fields(
                    EnergyCapabilityService.configuration_fields(section))) for section in sections}
        rows = self._row_map()
        for row in rows.values():
            scope = row.get("battery_scope")
            if not scope or not row.get("capability_field") or not EnergyCapabilityService.editable_definition(row):
                continue
            key = "battery:" + scope
            if key not in scopes:
                scopes[key] = (str(row.get("display_name") or row["battery_asset_id"]).split(": ")[0], {})
            scopes[key][1][row["capability_field"]] = row["property_id"]
        return {key: pair for key, pair in scopes.items() if pair[1]}

    async def async_step_local_yaml(self, user_input=None):
        scopes = self._local_configuration_scopes()
        if not scopes:
            return self.async_abort(reason="canonical_configuration_unavailable")
        schema = vol.Schema({vol.Required("scope"): SelectSelector(SelectSelectorConfig(
            options=[SelectOptionDict(value=key, label=pair[0]) for key, pair in scopes.items()],
            mode=SelectSelectorMode.DROPDOWN)),
            vol.Optional("editor", default="yaml"): SelectSelector(SelectSelectorConfig(
                options=[SelectOptionDict(value="yaml", label="YAML"),
                         SelectOptionDict(value="form", label="Form")],
                mode=SelectSelectorMode.DROPDOWN))})
        # The existing HA Options Flow is also the bundled editor transport.
        # Publish only the already admitted scope/alias/property identity, not
        # options, source bindings or secrets. No duplicate frontend mapping.
        placeholders = {"scopes": json.dumps({key: {"label": pair[0], "fields": pair[1]}
                                              for key, pair in scopes.items()}, ensure_ascii=False)}
        if user_input is None:
            return self.async_show_form(step_id="local_yaml", data_schema=schema,
                                        description_placeholders=placeholders)
        key = user_input.get("scope")
        editor = user_input.get("editor", "yaml")
        if set(user_input) - {"scope", "editor"} or key not in scopes or editor not in ("yaml", "form"):
            return self.async_show_form(step_id="local_yaml", data_schema=schema,
                                        errors={"base": "invalid_configuration"})
        if editor == "form":
            if key.startswith("battery:"):
                self._selected_battery_scope = key.split(":", 1)[1]
                return await self.async_step_battery_capability()
            return await getattr(self, "async_step_" + key)()
        try:
            self._open_local_scope("local_yaml_document", scopes[key][1])
        except (RuntimeError, ValueError):
            return self.async_abort(reason="canonical_configuration_unavailable")
        self._local_yaml_scope = key
        return await self.async_step_local_yaml_document()

    def _local_yaml_revision(self):
        return sha256(json.dumps([self.config_entry.entry_id, self._local_yaml_scope,
                                  self._local_revision], separators=(",", ":")).encode()).hexdigest()

    def _local_yaml_schema(self):
        import yaml
        from homeassistant.helpers.selector import TextSelector, TextSelectorConfig
        rows = self._row_map()
        values = {alias: rows[pid]["value"] for alias, pid in self._local_fields_open.items()
                  if pid in rows and rows[pid].get("value") is not None}
        document = yaml.safe_dump({"revision": self._local_yaml_revision(), self._local_yaml_scope: values},
                                  sort_keys=False, allow_unicode=True)
        return vol.Schema({vol.Required("yaml_text", default=document):
                           TextSelector(TextSelectorConfig(multiline=True))})

    async def async_step_local_yaml_document(self, user_input=None):
        if getattr(self, "_local_origin", None) != "local_yaml_document":
            return self.async_abort(reason="stale_local_configuration")
        scope = self._local_configuration_scopes().get(self._local_yaml_scope)
        if not scope or scope[1] != self._local_fields_open:
            return self.async_abort(reason="stale_local_configuration")
        schema = self._local_yaml_schema()
        if user_input is None:
            return self.async_show_form(step_id="local_yaml_document", data_schema=schema)
        self._local_preview = None
        try:
            if set(user_input) != {"yaml_text"}:
                raise ValueError("invalid_configuration")
            patch = _parse_finance_yaml(user_input["yaml_text"], self._local_yaml_revision(),
                scope_key=self._local_yaml_scope, allowed_keys=self._local_fields_open,
                stale_reason="stale_local_configuration")
            return self._preview_local_fields(patch)
        except (ValueError, TypeError) as exc:
            if str(exc) == "stale_local_configuration":
                return self.async_abort(reason="stale_local_configuration")
            return self.async_show_form(step_id="local_yaml_document", data_schema=schema,
                                        errors={"base": "invalid_configuration"})

    async def async_step_local_configuration_review(self, user_input=None):
        interaction = self._interaction()
        preview = getattr(self, "_local_preview", None)
        if (preview is None or interaction is None
                or interaction is not getattr(self, "_local_interaction", None)):
            return self.async_abort(reason="stale_local_configuration")
        if user_input is None:
            fields = self._local_fields_open
            patch = preview["patch"]
            return self._preview_local_fields({alias: patch[pid] for alias, pid in fields.items() if pid in patch})
        if set(user_input) != {"confirm"} or type(user_input["confirm"]) is not bool:
            self._local_preview = None
            return self.async_abort(reason="stale_local_configuration")
        if not user_input["confirm"]:
            self._local_preview = None
            if self._local_origin == "local_yaml_document":
                return await self.async_step_local_yaml()
            return await getattr(self, "async_step_" + self._local_origin)()
        self._local_preview = None
        try:
            results = await interaction.apply_local_configuration(preview)
        except (TypeError, ValueError):
            return self.async_abort(reason="stale_local_configuration")
        except RuntimeError:
            return self.async_abort(reason="local_configuration_unconfirmed")
        rows = self._row_map()
        for pid, result in results.items():
            if not confirmed_configuration_readback(result, result["requested_value"], rows.get(pid)):
                return self.async_abort(reason="local_configuration_unconfirmed")
        self._local_preview = None
        # The EnergyStore transaction has already persisted the exact changed
        # values. Do not copy them into HA Config Entry options or reload.
        return self.async_create_entry(title="", data=dict(self.config_entry.options))

    async def async_step_init(self, user_input=None):
        return self.async_show_menu(
            step_id="init",
            menu_options=["pricing", "strategy", "metering", "planner", "frontend", "local_yaml"],
        )

    async def async_step_frontend(self, user_input=None):
        """Enable bundled UX without changing backend configuration."""
        if user_input is not None:
            return self.async_create_entry(title="", data={**self.config_entry.options, **user_input})
        return self.async_show_form(
            step_id="frontend",
            data_schema=vol.Schema({
                vol.Required(UX_OPTION, default=self.config_entry.options.get(UX_OPTION, True) is True): bool,
            }),
        )

    async def async_step_pricing(self, user_input=None):
        return await self._edit(
            step_id="pricing",
            fields=EnergyCapabilityService.configuration_fields("pricing"),
            user_input=user_input,
        )

    async def async_step_strategy(self, user_input=None):
        return self.async_show_menu(
            step_id="strategy",
            menu_options=["home", "battery", "battery_capabilities", "solar", "grid", "ev_charging", "resilience"],
        )

    async def async_step_metering(self, user_input=None):
        return await self._edit(
            step_id="metering",
            fields=EnergyCapabilityService.configuration_fields("metering"),
            user_input=user_input,
        )

    async def async_step_home(self, user_input=None):
        return await self._edit(
            step_id="home",
            fields=EnergyCapabilityService.configuration_fields("home"),
            user_input=user_input,
        )

    async def async_step_battery(self, user_input=None):
        return await self._edit(
            step_id="battery",
            fields=EnergyCapabilityService.configuration_fields("battery"),
            user_input=user_input,
        )

    async def async_step_battery_capabilities(self, user_input=None):
        """Select an existing accepted battery; no new asset or hardware write."""
        rows = [row for row in self._row_map().values() if row.get("battery_scope")]
        units = {}
        runtime = self._state().get("runtime")
        assets = (runtime.snapshot.get("logical_assets") or []) if runtime is not None else []
        names = {asset.get("asset_id"): str(asset.get("display_name") or asset.get("asset_id"))
                 for asset in assets}
        for row in rows:
            units[row["battery_scope"]] = names.get(row["battery_asset_id"], row["battery_asset_id"])
        if not units:
            return self.async_abort(reason="canonical_configuration_unavailable")
        schema = vol.Schema({vol.Required("battery"): SelectSelector(SelectSelectorConfig(
            options=[SelectOptionDict(value=scope, label=label) for scope, label in units.items()],
            mode=SelectSelectorMode.DROPDOWN))})
        if user_input is None:
            return self.async_show_form(step_id="battery_capabilities", data_schema=schema)
        if user_input.get("battery") not in units:
            return self.async_show_form(step_id="battery_capabilities", data_schema=schema,
                                        errors={"base": "invalid_configuration"})
        self._selected_battery_scope = user_input["battery"]
        return await self.async_step_battery_capability()

    async def async_step_battery_capability(self, user_input=None):
        scope = getattr(self, "_selected_battery_scope", None)
        fields = {row["capability_field"]: row["property_id"]
                  for row in self._row_map().values()
                  if scope is not None and row.get("battery_scope") == scope}
        return await self._edit(step_id="battery_capability", fields=fields, user_input=user_input)

    async def async_step_solar(self, user_input=None):
        return await self._edit(
            step_id="solar",
            fields=EnergyCapabilityService.configuration_fields("solar"),
            user_input=user_input,
        )

    async def async_step_grid(self, user_input=None):
        return await self._edit(
            step_id="grid",
            fields=EnergyCapabilityService.configuration_fields("grid"),
            user_input=user_input,
        )

    async def async_step_ev_charging(self, user_input=None):
        return await self._edit(
            step_id="ev_charging",
            fields=EnergyCapabilityService.configuration_fields("ev_charging"),
            user_input=user_input,
        )

    async def async_step_resilience(self, user_input=None):
        return await self._edit(
            step_id="resilience",
            fields=EnergyCapabilityService.configuration_fields("resilience"),
            user_input=user_input,
        )


    async def async_step_planner(self, user_input=None):
        """Select the operational planner or edit its independent connection."""
        return self.async_show_menu(
            step_id="planner",
            menu_options=["planner_selection", "core_planning_publication", "core_finance_forecast", "core_finance_yaml", "emhass", "haeo", "akkudoktor_eos", "planner_yaml"],
        )

    async def async_step_core_planning_publication(self, user_input=None):
        """Explicit read-only publication, never an automatic execution grant."""
        return await self._edit_planner_scope("core_planning_publication", user_input)


    def _finance_revision(self):
        return _finance_handoff_revision(self.config_entry.entry_id, dict(self.config_entry.options))

    def _open_finance_scope(self, step_id):
        self._finance_scope_revision = self._finance_revision()
        self._finance_origin = step_id
        self._finance_pending = None

    def _finance_form(self):
        values = _finance_handoff_values(self.config_entry.options)
        return vol.Schema({
            vol.Required(key, default=values[key]): bool if key != _FINANCE_KEYS[2] else str
            for key in _FINANCE_KEYS
        })

    async def async_step_core_finance_forecast(self, user_input=None):
        """One reviewed Config Entry transaction; no tariff or forecast writer."""
        if user_input is None:
            self._open_finance_scope("core_finance_forecast")
            return self.async_show_form(step_id="core_finance_forecast", data_schema=self._finance_form())
        if (getattr(self, "_finance_origin", None) != "core_finance_forecast"
                or getattr(self, "_finance_scope_revision", None) != self._finance_revision()):
            return self.async_abort(reason="stale_finance_configuration")
        self._finance_pending = None
        try:
            return self._preview_finance_handoff(user_input)
        except (ValueError, TypeError):
            return self.async_show_form(step_id="core_finance_forecast",
                data_schema=self._finance_form(), errors={"base": "invalid_configuration"})

    def _finance_yaml_form(self):
        import yaml
        from homeassistant.helpers.selector import TextSelector, TextSelectorConfig
        document = yaml.safe_dump({"revision": self._finance_scope_revision,
                                   "finance": _finance_handoff_values(self.config_entry.options)},
                                  sort_keys=False, allow_unicode=True)
        return vol.Schema({vol.Required("yaml_text", default=document):
                           TextSelector(TextSelectorConfig(multiline=True))})

    async def async_step_core_finance_yaml(self, user_input=None):
        if user_input is None:
            self._open_finance_scope("core_finance_yaml")
            return self.async_show_form(step_id="core_finance_yaml", data_schema=self._finance_yaml_form())
        if (getattr(self, "_finance_origin", None) != "core_finance_yaml"
                or getattr(self, "_finance_scope_revision", None) != self._finance_revision()):
            return self.async_abort(reason="stale_finance_configuration")
        self._finance_pending = None
        try:
            if set(user_input) != {"yaml_text"}:
                raise ValueError("invalid_configuration")
            patch = _parse_finance_yaml(user_input["yaml_text"], self._finance_scope_revision)
            return self._preview_finance_handoff(patch)
        except (ValueError, TypeError) as exc:
            if str(exc) == "stale_finance_configuration":
                return self.async_abort(reason="stale_finance_configuration")
            return self.async_show_form(step_id="core_finance_yaml",
                data_schema=self._finance_yaml_form(), errors={"base": "invalid_configuration"})

    def _preview_finance_handoff(self, patch):
        current = dict(self.config_entry.options)
        proposed = _merge_finance_handoff(current, patch)
        before, after = _finance_handoff_values(current), _finance_handoff_values(proposed)
        self._finance_pending = dict(patch)
        self._finance_preview_values = after
        changes = {key: {"before": before[key], "after": after[key]}
                   for key in _FINANCE_KEYS if before[key] != after[key]}
        return self.async_show_form(step_id="core_finance_review",
            data_schema=vol.Schema({vol.Required("confirm", default=False): bool}),
            description_placeholders={"changes": json.dumps(changes, ensure_ascii=False, indent=2)})

    async def async_step_core_finance_review(self, user_input=None):
        pending = getattr(self, "_finance_pending", None)
        if (pending is None or getattr(self, "_finance_origin", None) not in
                ("core_finance_forecast", "core_finance_yaml")
                or getattr(self, "_finance_scope_revision", None) != self._finance_revision()):
            self._finance_pending = None
            return self.async_abort(reason="stale_finance_configuration")
        if user_input is None:
            return self._preview_finance_handoff(pending)
        if set(user_input) != {"confirm"} or type(user_input["confirm"]) is not bool:
            self._finance_pending = None
            return self.async_abort(reason="stale_finance_configuration")
        if not user_input["confirm"]:
            self._finance_pending = None
            return await (self.async_step_core_finance_yaml() if self._finance_origin == "core_finance_yaml"
                          else self.async_step_core_finance_forecast())
        self._finance_pending = None
        try:
            options = _merge_finance_handoff(dict(self.config_entry.options), pending)
        except (ValueError, TypeError):
            return self.async_abort(reason="stale_finance_configuration")
        if _finance_handoff_values(options) != self._finance_preview_values:
            return self.async_abort(reason="stale_finance_configuration")
        # HA OptionsFlowManager persists this exact options mapping before
        # returning CREATE_ENTRY; existing update listener owns module reload.
        return self.async_create_entry(title="", data=options)

    async def async_step_planner_selection(self, user_input=None):
        return await self._edit_planner_scope("planner_selection", user_input)

    def _connection_settings(self, provider_id: str) -> dict[str, Any]:
        options = dict(self.config_entry.options)
        saved = options.get("planner_connections") or {}
        row = saved.get(provider_id) if isinstance(saved, dict) else None
        if isinstance(row, dict):
            return dict(row)
        if provider_id == "emhass" and options.get("emhass_url"):
            return {"url": options["emhass_url"],
                    "timeout_seconds": options.get("emhass_timeout_seconds", 30)}
        return {}

    def _planner_fields(self, scope):
        """Current values and bounded native editor metadata for one existing scope."""
        options = dict(self.config_entry.options)
        if scope == "planner_selection":
            current = str(options.get("planner_provider") or "rhi_deterministic")
            choices = available_selection_ids(options)
            catalog = provider_catalog()
            if current not in choices:
                choices = (*choices, current)
            return {"planner_provider": current}, {"planner_provider": {
                "kind": "select", "choices": [{"value": key, "label": catalog[key].label
                    if key in catalog else f"Unknown provider ({key})"} for key in choices]}}
        if scope == "core_planning_publication":
            key = "core_planning_activity_publication"
            return {key: options.get(key) is True}, {key: {"kind": "boolean"}}
        current = self._connection_settings(scope)
        if scope == "haeo":
            entries = self.hass.config_entries.async_entries("haeo")
            choices = [{"value": entry.entry_id, "label": str(entry.title or entry.entry_id)}
                       for entry in entries]
            if not choices:
                raise ValueError("haeo_config_entry_missing")
            # No implicit choice of the first installed entry.
            return {"config_entry_id": current.get("config_entry_id") or ""}, {
                "config_entry_id": {"kind": "select", "choices": choices}}
        if scope not in ("emhass", "akkudoktor_eos"):
            raise ValueError("invalid_configuration")
        values = {"url": current.get("url") or "",
                  "timeout_seconds": current.get("timeout_seconds", 30)}
        fields = {"url": {"kind": "text"}, "timeout_seconds": {"kind": "integer", "min": 1, "max": 300}}
        if scope == "akkudoktor_eos":
            values["protocol"] = current.get("protocol") or ""
            fields["protocol"] = {"kind": "select", "choices": [
                {"value": "legacy_optimize_v0", "label": "/optimize"},
                {"value": "v1_optimize", "label": "/v1/optimize"}]}
        return values, fields

    def _planner_scope_revision(self, scope):
        options = dict(self.config_entry.options)
        if scope in ("planner_selection", "core_planning_publication"):
            key = "planner_provider" if scope == "planner_selection" else "core_planning_activity_publication"
            payload = {key: options[key]} if key in options else {}
        else:
            connections = options.get("planner_connections") or {}
            if not isinstance(connections, dict):
                raise ValueError("invalid_configuration")
            payload = {scope: connections[scope]} if scope in connections else {}
            if scope == "emhass":
                payload.update({key: options[key] for key in ("emhass_url", "emhass_timeout_seconds")
                                if key in options})
        return sha256(json.dumps([self.config_entry.entry_id, scope, payload],
                                 sort_keys=True, allow_nan=False).encode()).hexdigest()

    def _planner_form(self, scope, values, fields, errors=None):
        schema = {}
        for key, field in fields.items():
            value = values[key]
            if field["kind"] == "select":
                validator = SelectSelector(SelectSelectorConfig(
                    options=[SelectOptionDict(value=row["value"], label=row["label"])
                             for row in field["choices"]], mode=SelectSelectorMode.DROPDOWN))
            elif field["kind"] == "integer":
                validator = vol.All(int, vol.Range(min=field["min"], max=field["max"]))
            else:
                validator = bool if field["kind"] == "boolean" else str
            required = vol.Required(key, default=value) if value != "" else vol.Required(key)
            schema[required] = validator
        # Response-only data for the bundled card; no second configuration store.
        return self.async_show_form(step_id=scope, data_schema=vol.Schema(schema), errors=errors or {},
            description_placeholders={"editor": json.dumps({"values": values, "fields": fields},
                                                           ensure_ascii=False)})

    def _merge_planner_scope(self, scope, patch):
        current, fields = self._planner_fields(scope)
        if not isinstance(patch, dict) or set(patch) - set(fields):
            raise ValueError("invalid_configuration")
        values = {**current, **patch}
        options = dict(self.config_entry.options)
        if scope == "planner_selection":
            selected = values["planner_provider"]
            validate_provider_id(selected)
            if selected not in [row["value"] for row in fields["planner_provider"]["choices"]]:
                raise ValueError("invalid_configuration")
            validate_primary_provider_id(selected)
            if selected != current["planner_provider"]:
                options["planner_provider"] = selected
        elif scope == "core_planning_publication":
            key = "core_planning_activity_publication"
            if type(values[key]) is not bool:
                raise ValueError("invalid_configuration")
            if values[key] != current[key]:
                options[key] = values[key]
        else:
            if scope == "haeo":
                selected = values["config_entry_id"]
                if not isinstance(selected, str) or selected not in [
                        row["value"] for row in fields["config_entry_id"]["choices"]]:
                    raise ValueError("invalid_configuration")
            else:
                values["url"] = validate_planner_url(values["url"])
                timeout = values["timeout_seconds"]
                if type(timeout) is not int or not 1 <= timeout <= 300:
                    raise ValueError("invalid_configuration")
                if scope == "akkudoktor_eos" and values["protocol"] not in (
                        "legacy_optimize_v0", "v1_optimize"):
                    raise ValueError("invalid_configuration")
            if values != current:
                connections = options.get("planner_connections") or {}
                if not isinstance(connections, dict):
                    raise ValueError("invalid_configuration")
                options["planner_connections"] = {**connections,
                    scope: {**self._connection_settings(scope), **values}}
                if scope == "emhass":
                    # Existing migration aliases, derived from the same saved connection.
                    options["emhass_url"] = values["url"]
                    options["emhass_timeout_seconds"] = values["timeout_seconds"]
        return options, values

    def _preview_planner_scope(self, patch):
        scope, revision = self._planner_scope_open
        if revision != self._planner_scope_revision(scope):
            raise ValueError("stale_planner_configuration")
        before, _ = self._planner_fields(scope)
        _, after = self._merge_planner_scope(scope, patch)
        self._planner_pending = dict(patch)
        self._planner_preview = after
        changes = {key: {"before": before[key], "after": after[key]}
                   for key in before if before[key] != after[key]}
        return self.async_show_form(step_id="planner_review",
            data_schema=vol.Schema({vol.Required("confirm", default=False): bool}),
            description_placeholders={"changes": json.dumps(changes, ensure_ascii=False, indent=2)})

    async def _edit_planner_scope(self, scope, user_input):
        try:
            values, fields = self._planner_fields(scope)
            revision = self._planner_scope_revision(scope)
        except (ValueError, TypeError) as exc:
            return self.async_abort(reason="haeo_config_entry_missing" if str(exc) == "haeo_config_entry_missing"
                                    else "stale_planner_configuration")
        if user_input is None:
            self._planner_scope_open = (scope, revision)
            self._planner_origin = "form"
            self._planner_pending = None
            return self._planner_form(scope, values, fields)
        if getattr(self, "_planner_scope_open", None) != (scope, revision):
            return self.async_abort(reason="stale_planner_configuration")
        try:
            return self._preview_planner_scope(user_input)
        except (ValueError, TypeError) as exc:
            self._planner_pending = None
            error = ("emhass_activation_not_yet_supported" if scope == "planner_selection"
                     and str(exc) == "planner_primary_not_qualified:emhass" else "invalid_configuration")
            return self._planner_form(scope, values, fields, {"base": error})

    async def async_step_planner_review(self, user_input=None):
        scope, revision = getattr(self, "_planner_scope_open", (None, None))
        pending = getattr(self, "_planner_pending", None)
        if scope is None or pending is None:
            return self.async_abort(reason="stale_planner_configuration")
        try:
            if revision != self._planner_scope_revision(scope):
                raise ValueError("stale_planner_configuration")
            if user_input is None:
                return self._preview_planner_scope(pending)
            if set(user_input) != {"confirm"} or type(user_input["confirm"]) is not bool:
                raise ValueError("invalid_configuration")
            if not user_input["confirm"]:
                self._planner_pending = None
                if self._planner_origin == "yaml":
                    return await self.async_step_planner_yaml_document()
                return await self._edit_planner_scope(scope, None)
            options, after = self._merge_planner_scope(scope, pending)
            if after != self._planner_preview:
                raise ValueError("stale_planner_configuration")
        except (ValueError, TypeError):
            return self.async_abort(reason="stale_planner_configuration")
        self._planner_pending = None
        return self.async_create_entry(title="", data=options)

    async def async_step_emhass(self, user_input=None):
        return await self._edit_planner_scope("emhass", user_input)

    async def async_step_haeo(self, user_input=None):
        return await self._edit_planner_scope("haeo", user_input)

    async def async_step_akkudoktor_eos(self, user_input=None):
        return await self._edit_planner_scope("akkudoktor_eos", user_input)

    def _planner_yaml_scopes(self):
        catalog = provider_catalog()
        scopes = {"planner_selection": "Active planner",
                  "core_planning_publication": "Core Planning publication"}
        scopes.update({key: catalog[key].label for key in ("emhass", "haeo", "akkudoktor_eos")})
        available = {}
        for key, label in scopes.items():
            try:
                _, fields = self._planner_fields(key)
                self._planner_scope_revision(key)
            except (ValueError, TypeError):
                continue
            available[key] = {"label": label, "fields": list(fields)}
        return available

    async def async_step_planner_yaml(self, user_input=None):
        scopes = self._planner_yaml_scopes()
        if not scopes:
            return self.async_abort(reason="stale_planner_configuration")
        schema = vol.Schema({vol.Required("scope"): SelectSelector(SelectSelectorConfig(
            options=[SelectOptionDict(value=key, label=row["label"]) for key, row in scopes.items()],
            mode=SelectSelectorMode.DROPDOWN))})
        placeholders = {"scopes": json.dumps(scopes, ensure_ascii=False)}
        if user_input is None:
            return self.async_show_form(step_id="planner_yaml", data_schema=schema,
                                        description_placeholders=placeholders)
        if set(user_input) != {"scope"} or user_input.get("scope") not in scopes:
            return self.async_show_form(step_id="planner_yaml", data_schema=schema,
                description_placeholders=placeholders, errors={"base": "invalid_configuration"})
        scope = user_input["scope"]
        self._planner_scope_open = (scope, self._planner_scope_revision(scope))
        self._planner_origin = "yaml"
        self._planner_pending = None
        return await self.async_step_planner_yaml_document()

    def _planner_yaml_form(self, scope, revision, values, fields, errors=None):
        import yaml
        from homeassistant.helpers.selector import TextSelector, TextSelectorConfig
        document = yaml.safe_dump({"revision": revision, scope: values}, sort_keys=False, allow_unicode=True)
        return self.async_show_form(step_id="planner_yaml_document",
            data_schema=vol.Schema({vol.Required("yaml_text", default=document):
                                   TextSelector(TextSelectorConfig(multiline=True))}),
            errors=errors or {}, description_placeholders={"scope": scope, "editor": json.dumps(
                {"values": values, "fields": fields}, ensure_ascii=False)})

    async def async_step_planner_yaml_document(self, user_input=None):
        scope, revision = getattr(self, "_planner_scope_open", (None, None))
        try:
            if scope is None or self._planner_origin != "yaml" or revision != self._planner_scope_revision(scope):
                raise ValueError("stale_planner_configuration")
            values, fields = self._planner_fields(scope)
        except (ValueError, TypeError):
            return self.async_abort(reason="stale_planner_configuration")
        if user_input is None:
            return self._planner_yaml_form(scope, revision, values, fields)
        try:
            if set(user_input) != {"yaml_text"}:
                raise ValueError("invalid_configuration")
            patch = _parse_finance_yaml(user_input["yaml_text"], revision, scope_key=scope,
                allowed_keys=fields, stale_reason="stale_planner_configuration")
            return self._preview_planner_scope(patch)
        except (ValueError, TypeError) as exc:
            self._planner_pending = None
            if str(exc) == "stale_planner_configuration":
                return self.async_abort(reason="stale_planner_configuration")
            return self._planner_yaml_form(scope, revision, values, fields, {"base": "invalid_configuration"})
