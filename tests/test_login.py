"""RMD firmware that requires a login (seen on RMD 4.3.0)."""

from __future__ import annotations

from urllib.parse import parse_qs

from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)

from custom_components.lg_resu_rmd.const import DOMAIN
from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_USER, ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_NAME, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from .conftest import HOST, NAME, PAGES, SERIAL, page

PASSWORD = "p&ss=w+rd%"
UNAUTHORIZED = b'{"state":401,"StateStr":"Authentication required"}'


class LockedRmd:
    """Answers 401 to every page until /loginpwd succeeds, like RMD 4.3.0."""

    def __init__(
        self, aioclient_mock: AiohttpClientMocker, password: str = PASSWORD
    ) -> None:
        self.password = password
        self.logged_in = False
        self.logins: list[dict[str, list[str]]] = []
        aioclient_mock.post(f"http://{HOST}/loginpwd", side_effect=self._login)
        for name in PAGES:
            aioclient_mock.get(f"http://{HOST}/{name}", side_effect=self._page(name))

    async def _login(self, method, url, data):
        form = parse_qs(data)
        self.logins.append(form)
        ok = form.get("pwd") == [self.password]
        self.logged_in = ok
        body = '{"state":0,"token":"t","expiresIn":1800}' if ok else '{"state":3}'
        return AiohttpClientMockResponse(method, url, text=body)

    def _page(self, name: str):
        async def _get(method, url, data):
            if not self.logged_in:
                return AiohttpClientMockResponse(
                    method, url, status=401, response=UNAUTHORIZED
                )
            return AiohttpClientMockResponse(method, url, response=page("pack91", name))

        return _get


async def test_user_flow_asks_for_login_when_required(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    rmd = LockedRmd(aioclient_mock)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST, CONF_NAME: NAME}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "credentials"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: "installer", CONF_PASSWORD: "wrong"}
    )
    assert result["errors"] == {"base": "invalid_auth"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: "Installer", CONF_PASSWORD: PASSWORD}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == SERIAL
    assert result["data"] == {
        CONF_HOST: HOST,
        CONF_USERNAME: "Installer",
        CONF_PASSWORD: PASSWORD,
    }
    # Form-encoded so & = + % survive; the web UI lower-cases the username.
    assert rmd.logins[-1] == {"user": ["installer"], "pwd": [PASSWORD]}


async def test_setup_logs_in_and_reads(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    rmd = LockedRmd(aioclient_mock)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=NAME,
        unique_id=SERIAL,
        data={CONF_HOST: HOST, CONF_USERNAME: "installer", CONF_PASSWORD: PASSWORD},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get("sensor.lg_resu16h_1_soc") is not None
    assert len(rmd.logins) == 1  # one login, then the session is reused

    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_rejected_login_starts_reauth_without_retrying(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    rmd = LockedRmd(aioclient_mock, password="changed")
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=NAME,
        unique_id=SERIAL,
        data={CONF_HOST: HOST, CONF_USERNAME: "installer", CONF_PASSWORD: PASSWORD},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert len(rmd.logins) == 1  # no hammering that would keep it locked out
    flows = hass.config_entries.flow.async_progress()
    assert [f["context"]["source"] for f in flows] == [SOURCE_REAUTH]

    result = await hass.config_entries.flow.async_configure(
        flows[0]["flow_id"], {CONF_USERNAME: "installer", CONF_PASSWORD: "changed"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_PASSWORD] == "changed"


async def test_existing_entry_without_login_asks_for_one(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A pack whose firmware starts requiring a login (e.g. after an RMD update)."""
    LockedRmd(aioclient_mock)
    entry = MockConfigEntry(
        domain=DOMAIN, title=NAME, unique_id=SERIAL, data={CONF_HOST: HOST}
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress()
    assert [f["context"]["source"] for f in flows] == [SOURCE_REAUTH]


async def test_diagnostics_redact_credentials(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, hass_client
) -> None:
    from pytest_homeassistant_custom_component.components.diagnostics import (
        get_diagnostics_for_config_entry,
    )

    from homeassistant.setup import async_setup_component

    LockedRmd(aioclient_mock)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=NAME,
        unique_id=SERIAL,
        data={CONF_HOST: HOST, CONF_USERNAME: "installer", CONF_PASSWORD: PASSWORD},
    )
    entry.add_to_hass(hass)
    assert await async_setup_component(hass, "diagnostics", {})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    diag = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    assert PASSWORD not in str(diag)
    assert diag["entry"]["data"][CONF_PASSWORD] == "**REDACTED**"
