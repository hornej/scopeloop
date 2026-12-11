import pytest

from scopeloop.instruments.base import InstrumentError
from scopeloop.instruments.siglent_scope import SiglentSDS1000X


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,args,response,expected",
    [
        ("set_channel_scale", ("CH1", 2), "C1:VDIV 2.00E+00V", "C1:VDIV 2.000000E+00V"),
        ("set_channel_offset", ("CH2", -4), "C2:OFST -4.00E+00V", "C2:OFST -4.000000E+00V"),
        ("set_timebase", (0.005,), "TDIV 5.00E-03S", "TDIV 5.000000E-03S"),
        ("set_trigger_level", (0.8, "CH4"), "C4:TRLV 8.00E-01V", "C4:TRLV 8.000000E-01V"),
    ],
)
async def test_numeric_settings_have_units_and_are_read_back(
    monkeypatch, method, args, response, expected
):
    scope = SiglentSDS1000X("192.0.2.1")
    writes, queries = [], []

    async def write(command):
        writes.append(command)

    async def query(command):
        queries.append(command)
        return response

    monkeypatch.setattr(scope, "_write", write)
    monkeypatch.setattr(scope, "_query", query)
    await getattr(scope, method)(*args)
    assert writes == [expected]
    assert queries == [expected.split()[0] + "?"]


@pytest.mark.asyncio
async def test_ignored_setting_is_not_reported_as_success(monkeypatch):
    scope = SiglentSDS1000X("192.0.2.1")

    async def write(command):
        pass

    async def query(command):
        return "C1:VDIV 5.00E-03V"

    monkeypatch.setattr(scope, "_write", write)
    monkeypatch.setattr(scope, "_query", query)
    with pytest.raises(InstrumentError, match="did not apply"):
        await scope.set_channel_scale("CH1", 2)
