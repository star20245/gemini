import re
from abc import ABC, abstractmethod
from typing import List, Dict, Optional
from pydantic import BaseModel, Field


class DictItem(BaseModel):
    """单个字典枚举项"""
    value: str = Field(description="字典项存储值/编码 (如 '1', '.doc')")
    label: str = Field(description="字典项业务展示名称 (如 '送审版', 'Word文档')")


class DictDefinition(BaseModel):
    """单个系统字典定义"""
    dict_code: str = Field(description="字典唯一编码")
    dict_name: str = Field(default="", description="字典中文名称")
    items: List[DictItem] = Field(default_factory=list)
    source: str = Field(default="UNKNOWN", description="来源标识: CODE_LITERAL | REPO_STATIC | DICT_SNAPSHOT")

    def source_tag(self) -> str:
        mapping = {
            "CODE_LITERAL": "源码字面量",
            "REPO_STATIC": "仓库枚举",
            "DICT_SNAPSHOT": "字典快照",
        }
        return mapping.get(self.source, self.source or "外部字典")


class RuntimeConfigSpec(BaseModel):
    """外部化部署参数或全局运行开关说明"""
    key: str = Field(description="配置项键名")
    description: str = Field(default="", description="业务含义说明")
    default_or_value: str = Field(default="", description="当前值或默认值")
    source: str = Field(default="CONTEXT_SNAPSHOT", description="配置来源")


class DictCatalog(BaseModel):
    """全局解析后的字典与先验配置目录"""
    dictionaries: Dict[str, DictDefinition] = Field(default_factory=dict)
    runtime_configs: List[RuntimeConfigSpec] = Field(default_factory=list)
    unresolved_codes: Dict[str, List[str]] = Field(
        default_factory=dict,
        description="未命中编码 -> 引用它的功能名称列表"
    )

    @staticmethod
    def anchor_slug(dict_code: str) -> str:
        """生成 Markdown 锚点 slug，兼容 GitHub/GitLab 标题跳转"""
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", (dict_code or "").strip().lower()).strip("-")
        return slug or "dict"

    def get(self, dict_code: str) -> Optional[DictDefinition]:
        if not dict_code:
            return None
        code = dict_code.strip()
        if code in self.dictionaries:
            return self.dictionaries[code]
        code_upper = code.upper()
        for k, v in self.dictionaries.items():
            if k.upper() == code_upper:
                return v
        return None

    def merge_from(self, other: "DictCatalog") -> None:
        """按后入覆盖前入的原则合并另一份字典目录"""
        for code, definition in other.dictionaries.items():
            existing_key = None
            for k in self.dictionaries:
                if k.upper() == code.upper():
                    existing_key = k
                    break
            target_key = existing_key or code
            if existing_key and not definition.dict_name:
                definition = definition.model_copy(update={"dict_name": self.dictionaries[existing_key].dict_name})
            self.dictionaries[target_key] = definition

        existing_cfg_keys = {c.key: idx for idx, c in enumerate(self.runtime_configs)}
        for cfg in other.runtime_configs:
            if cfg.key in existing_cfg_keys:
                self.runtime_configs[existing_cfg_keys[cfg.key]] = cfg
            else:
                existing_cfg_keys[cfg.key] = len(self.runtime_configs)
                self.runtime_configs.append(cfg)

    def format_for_prompt(
        self,
        dict_codes: List[str],
        small_threshold: int = 8,
        sample_size: int = 5
    ) -> str:
        """
        将本页关联的字典编码格式化为轻量化 Prompt 上下文：
        - 小字典 (<= small_threshold 项): 全量列出枚举项
        - 大字典 (> small_threshold 项): 列出名称、总数与前 sample_size 个代表样本
        - 未命中编码: 明确告知模型禁止猜测示例值
        """
        seen = set()
        lines: List[str] = []
        for raw_code in dict_codes:
            code = (raw_code or "").strip()
            if not code or code.upper() in seen:
                continue
            seen.add(code.upper())

            defn = self.get(code)
            if defn and defn.items:
                tag = defn.source_tag()
                name_part = f"（{defn.dict_name}）" if defn.dict_name else ""
                if len(defn.items) <= small_threshold:
                    items_str = "、".join(
                        f"{it.label}({it.value})" if it.label and it.label != it.value else it.value
                        for it in defn.items
                    )
                    lines.append(f"- `{code}`{name_part} [{tag}] 完整选项({len(defn.items)}项): {items_str}")
                else:
                    samples = "、".join(
                        f"{it.label}({it.value})" if it.label and it.label != it.value else it.value
                        for it in defn.items[:sample_size]
                    )
                    lines.append(
                        f"- `{code}`{name_part} [{tag}] 共 {len(defn.items)} 项，代表选项: {samples} 等"
                        f"（完整清单见全局数据字典，编写测试/规则时仅可使用真实代表项或说明遵循该字典）"
                    )
            else:
                lines.append(
                    f"- `{code}` [待补录字典]: 当前仅存在字典编码，未提供具体枚举值，**严禁推测或编造示例选项**"
                )
        return "\n".join(lines)

    def format_field_annotation(
        self,
        dict_code: str,
        small_threshold: int = 8,
        sample_size: int = 3,
        doc_link: str = "../DATA_DICTIONARY.md"
    ) -> str:
        """为单页 SRS 字段说明生成标准化的字典来源标注或全局字典跳转链接"""
        code = (dict_code or "").strip()
        if not code:
            return ""
        defn = self.get(code)
        if defn and defn.items:
            tag = defn.source_tag()
            if len(defn.items) <= small_threshold:
                items_str = " / ".join(
                    f"{it.label}({it.value})" if it.label and it.label != it.value else it.value
                    for it in defn.items
                )
                return f"[{tag}] 字典 `{code}`：{items_str}"
            samples = "、".join(
                it.label or it.value for it in defn.items[:sample_size]
            )
            slug = self.anchor_slug(defn.dict_code)
            return (
                f"[{tag}] 字典 `{code}`（共 {len(defn.items)} 项，如 {samples} 等，"
                f"详见 [全局数据字典]({doc_link}#{slug})）"
            )
        return f"[待补录字典: `{code}`]"


class IDictProvider(ABC):
    """外部/静态字典元数据提供者 SPI"""

    @abstractmethod
    def load(self, project_root: str) -> DictCatalog:
        """从指定数据源加载并构建 DictCatalog"""
        pass
