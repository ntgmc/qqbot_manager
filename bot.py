from __future__ import annotations

import nonebot
from nonebot.adapters.milky import Adapter

from framework import (
    install_nonebot_framework,
    install_nonebot_framework_web,
    nonebot_framework_runtime_mode,
)


nonebot.init()
driver = nonebot.get_driver()
driver.register_adapter(Adapter)
framework_mode = nonebot_framework_runtime_mode(driver)
framework_runtime = (
    install_nonebot_framework(driver=driver)
    if framework_mode == "full"
    else install_nonebot_framework_web(driver=driver)
    if framework_mode == "web"
    else None
)
nonebot.load_from_toml("pyproject.toml")


if __name__ == "__main__":
    nonebot.run()
