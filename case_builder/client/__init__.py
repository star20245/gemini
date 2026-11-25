from .base import ClientEntry, UIRules, NetworkCall, IClientAdapter
from .registry import ClientAdapterRegistry
from .vue_adapter import VueAdapter
from .generic_adapter import GenericClientAdapter

# 默认注册内置适配器
ClientAdapterRegistry.register("vue", VueAdapter())
ClientAdapterRegistry.register("vue2", VueAdapter())
ClientAdapterRegistry.register("vue3", VueAdapter())
ClientAdapterRegistry.register("generic", GenericClientAdapter())

__all__ = [
    "ClientEntry",
    "UIRules",
    "NetworkCall",
    "IClientAdapter",
    "ClientAdapterRegistry",
    "VueAdapter",
    "GenericClientAdapter",
]
