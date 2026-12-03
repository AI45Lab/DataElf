"""Single source of input schemas and backend validation."""
from pydantic import BaseModel,ConfigDict,Field,model_validator
class Read(BaseModel):
    model_config=ConfigDict(extra='forbid',strict=True,json_schema_extra={'not':{'required':['cursor','offset_bytes']}})
    ref:str=Field(description='本任务不可变档案引用；不接受文件路径。')
    offset_bytes:int=Field(default=0,ge=0,description='UTF-8 字节偏移，首次为 0；必须位于字符边界且不超过 total_bytes。续页直接使用 next_request。')
    cursor:str|None=Field(default=None,description='仅兼容旧回执的游标，不能同时提供 offset_bytes；新调用使用字节偏移。')
    max_bytes:int=Field(default=4096,ge=4,le=16000)
    @model_validator(mode='after')
    def exclusive_position(self):
        if {'cursor','offset_bytes'}<=self.model_fields_set:
            raise ValueError('cursor and offset_bytes are mutually exclusive; use offset_bytes for new calls')
        return self
class Find(BaseModel):
    model_config=ConfigDict(extra='forbid',strict=True)
    kind:str|None=None
    tool:str|None=None
    artifact:str|None=None
    version:str|None=None
    keyword:str|None=Field(default=None,max_length=256)
    after_seq:int|None=Field(default=None,ge=0,description='事件序号，非时间戳。首次省略或 0；后续原样调用 next_request。')
    after:int=Field(default=0,ge=0,description='兼容旧调用的事件序号；不要与 after_seq 同时使用，不接受时间戳。')
    limit:int=Field(default=20,ge=1,le=50)
MODELS={'context_read':Read,'context_find':Find}
DESCRIPTIONS = {
    'context_read': '按本任务已授权的 ref 读取已归档输出。offset_bytes 是 UTF-8 字节偏移；续读同一份输出时沿用返回的 next_request。',
    'context_find': '按工具名或关键词查找本角色可读的历史档案，返回 ref。after_seq 是事件序号；需要下一批匹配项时沿用返回的 next_request。',
}


def schemas():
    return {name: {'schema': model.model_json_schema(), 'description': DESCRIPTIONS[name]}
            for name, model in MODELS.items()}


def execute(store,name,args):
    values=MODELS[name].model_validate(args).model_dump(exclude_unset=True)
    store.metric('archive_read' if name=='context_read' else 'archive_find',{'tool':name})
    return getattr(store,'read' if name=='context_read' else 'find')(**values)
