from typing import Dict
from .base import IClientAdapter


class ClientAdapterRegistry:
    """插件注册中心"""
    _adapters: Dict[str, IClientAdapter] = {}

    @classmethod
    def register(cls, framework_name: str, adapter: IClientAdapter):
        cls._adapters[framework_name.lower()] = adapter

    @classmethod
    def get(cls, framework_name: str) -> IClientAdapter:
        adapter = cls._adapters.get(framework_name.lower())
        if not adapter:
            available = ", ".join(cls._adapters.keys()) or "None"
            raise ValueError(f"未注册的客户端技术栈插件: '{framework_name}'。当前可用插件: [{available}]")
        return adapter

    @classmethod
    def list_frameworks(cls):
        return list(cls._adapters.keys())
