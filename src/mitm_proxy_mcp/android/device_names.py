import asyncio
import re

from .adb_client import ADBClient, ADBError


async def device_names() -> dict[str, str]:
    try:
        adb = ADBClient()
        devices = await adb.list_devices()
    except ADBError:
        return {}

    async def identify(serial: str) -> tuple[list[str], str]:
        try:
            code, output = await adb.shell(
                serial,
                "getprop ro.product.brand; getprop ro.product.model; ip -o addr show scope global",
                timeout=4,
            )
        except ADBError:
            return [], ""
        lines = output.splitlines()
        if code or len(lines) < 3:
            return [], ""
        brand, model = lines[:2]
        name = (
            model
            if model.lower().startswith(brand.lower())
            else f"{brand} {model}".strip()
        )
        return re.findall(r"\binet6? ([^/\s]+)/", "\n".join(lines[2:])), name

    # Match only unambiguous interface addresses; never borrow the first USB
    # device's model for an unrelated Wi-Fi client.
    #
    # 仅使用唯一匹配的接口地址，避免给其他 Wi-Fi 客户端套用首台 USB 设备的型号。
    names: dict[str, str] = {}
    for addresses, name in await asyncio.gather(
        *(identify(d.serial) for d in devices if d.is_online)
    ):
        for ip in set(addresses):
            names[ip] = "" if ip in names else name
    return names
