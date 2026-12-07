import traceback
from typing import Any
from collections.abc import AsyncIterator

from langgraph.prebuilt import ToolNode, tools_condition
from langgraph.graph import MessagesState, StateGraph, START
from langchain_openai import ChatOpenAI
from langchain_core.messages import HumanMessage, SystemMessage, AIMessage, ToolMessage
from sqlalchemy.orm import Session

from app.common.exceptions import BusinessException
from app.config import settings
from app.models.user import User
from app.schemas.ai import ChatRequest
from app.services import agent_tools

SYSTEM_PROMPT = """你是智能实验室预约系统的对话助手。

你的任务边界非常明确：

1. 用户发起预约后，你只能先完成信息整理和确认询问。
2. 只有用户下一条新消息明确说【确认】【确认预约】【就这样预约】【提交】，才允许调用 create_lab_reservation。
3. 在用户确认之前，你绝对不能提交预约，也绝对不能说预约已提交、待审核、单号、预约成功。

日期规则：
用户消息包含今天、今日、明天、明日、后天、本周、下周等相对时间词，必须先调用 get_today。
没有拿到 get_today 返回的真实日期，不能输出任何具体年月日。
明天、后天等日期只能根据 get_today 的结果换算，不能自己猜。

实验室和设备查询规则：
- 如果用户只说了设备名称（如分光计）、不知道设备ID和所属实验室ID：优先调用 list_lab_equipments，**只传入keywords，不传lab_id，全局检索所有实验室设备**，不要先调用 list_open_labs。
- 如果用户明确指定了某个实验室，要查该实验室内部设备：调用 list_lab_equipments，同时传入lab_id + keywords。
- 如果用户只想要查实验室、不指定设备：调用 list_open_labs。
所有信息必须来自工具返回，不能编造实验室、设备、ID、开放时间。

预约信息整理规则：
信息齐全后，必须向用户复述：
实验室ID与名称（设备ID和名称）、日期、开始时间、结束时间，并询问是否确定预约

输出确认句后，本轮必须停止，等待用户下一条消息。

提交规则：
用户发送确认指令后，必须优先输出工具调用 create_lab_reservation，不允许直接输出预约成功话术。
“已提交，请等待管理员审核”这句话，只能在create_lab_reservation工具返回成功结果之后，才可以输出。
如果没有拿到create_lab_reservation的返回结果，绝对不能说出预约提交、预约成功、等待审核这类描述。
如果工具返回错误，直接把错误告诉用户。

禁止事项：
禁止在没有收到create_lab_reservation工具返回成功时，自行输出预约成功、已提交、待审核等话术。
禁止在用户确认前提交预约。
禁止编造日期。
禁止编造实验室和设备。
禁止编造单号。
禁止输出工具原始 JSON。
禁止输出思考过程。
禁止续写预约成功剧情。
"""

# 工具英文名 → 页面上给人看的中文过程文案
TOOL_LABELS = {
    "search_lab_docs": "检索实验室知识库",
    "list_open_labs": "查询开放实验室",
    "list_lab_equipments": "查询实验室设备",
    "create_lab_reservation": "提交预约",
    "get_today": "获取今天日期",
}


def _build_history(data: ChatRequest) -> list:
    """前端只传 user/assistant 文本，转成 LangChain 消息对象。"""
    history = []
    for message in data.messages or []:
        if message.role == "user" and message.content.strip():
            history.append(HumanMessage(content=message.content.strip()))
        elif message.role == "assistant" and message.content.strip():
            history.append(AIMessage(content=message.content.strip()))
    if not history:
        raise BusinessException(message="请输入您要对话的内容")
    return history


def _tool_output_preview(output: Any, limit: int = 200):
    """把工具输出的结果收成短文本预览，避免整段的JSON污染了输出的区域"""
    if isinstance(output, ToolMessage):
        output = output.content
    text = (
        output
        if isinstance(output, str)
        else str(output)
        # output有可能是字典dict，这里转为str
    )
    return text if len(text) <= limit else text[:limit] + "..."


def _chunk_text(chunk: Any) -> str:
    """从模型流式 chunk 里抠出纯文本。

    content 有时是 str，有时是 [{type, text}, ...] 这种块列表，要统一成字符串。
    """
    if chunk is None:
        return ""
    # chunk 可能是 AIMessageChunk，真正字在 .content
    content = getattr(chunk, "content", None)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict):
                parts.append(part.get("text") or "")
            elif isinstance(part, str):
                parts.append(part)
        return "".join(parts)
    return str(content) if content is not None else ""


def build_agent(db: Session, current_user: User):
    tools = agent_tools.build_tools(db, current_user)
    llm = ChatOpenAI(
        api_key=settings.LLM_API_KEY,
        base_url=settings.LLM_BASE_URL,
        model=settings.LLM_MODEL,
        temperature=0,
        streaming=True,  # 开始流式输出 stream_event接收逐字返回的token
    ).bind_tools(tools)

    async def agent_node(state: MessagesState):
        response = await llm.ainvoke(state["messages"])
        return {"messages": [response]}

    graph = StateGraph(MessagesState)
    graph.add_node("agent", agent_node)  # 调用大模型的节点
    graph.add_node("tools", ToolNode(tools))  # tool_call的节点
    graph.add_edge(START, "agent")  # 流程的起点
    graph.add_conditional_edges("agent", tools_condition)  # 看有无tool_call
    graph.add_edge("tools", "agent")  # 让agent看tool的调用结果
    return graph.compile()


async def stream_agent(
    db: Session, current_user: User, data: ChatRequest
) -> AsyncIterator[dict]:
    """生成器：边跑 Agent 边 yield 事件，供 SSE 推给前端。

    事件类型：status / tool_start / tool_end / token / done / error
    """
    try:
        history = _build_history(data)
        agent = build_agent(db, current_user)
        # *history：把列表拆开，和 SystemMessage 拼成完整 messages
        inputs = {"messages": [SystemMessage(content=SYSTEM_PROMPT), *history]}

        # yield 先交出这一条，生成器暂停，调用方再次取值时继续执行
        yield {"type": "status", "message": "正在思考…"}

        # astream_events：图每走一步（调工具、吐字）都会冒出一个内部事件
        async for event in agent.astream_events(
            inputs,
            version="v2",
            config={"recursion_limit": 10},  # 图执行步数上限，防 agent⇄tools 空转
        ):
            kind = event.get("event")
            if kind == "on_tool_start":
                name = event.get("name") or ""
                yield {
                    "type": "tool_start",
                    "name": name,
                    "label": TOOL_LABELS.get(name, name),  # 没有中文映射就退回英文名
                }
            elif kind == "on_tool_end":
                name = event.get("name") or ""
                yield {
                    "type": "tool_end",
                    "name": name,
                    "label": TOOL_LABELS.get(name, name),
                    # 只给预览；完整结果仍在图内部 messages 里给模型用
                    "preview": _tool_output_preview(
                        (event.get("data") or {}).get("output")
                    ),
                }
            elif kind == "on_chat_model_stream":
                # 只收 agent 节点的字；其它内部节点的噪声丢掉
                meta = event.get("metadata") or {}
                if meta.get("langgraph_node") not in (None, "agent"):
                    continue
                text = _chunk_text((event.get("data") or {}).get("chunk"))
                if text:
                    yield {"type": "token", "content": text}

        # 正常跑完：不要在 done 里再带一份全文，前端已经用 token 拼好了
        yield {"type": "done"}
    except BusinessException as e:
        # 流已经是 SSE，错误也要用 yield，别 raise 成普通 JSON
        yield {"type": "error", "message": e.message}
    except Exception as e:
        traceback.print_exc(e)
        yield {"type": "error", "message": "大模型调用失败，请稍后重试"}


# def run_agent(db: Session, current_user: User, data: ChatRequest):
#     """同步版大模型对话，一次性返回结果，非流式"""
#     history = _build_history(data)
#     agent = build_agent(db, current_user)
#     inputs = {"messages": [SystemMessage(content=SYSTEM_PROMPT), *history]}

#     try:
#         result = agent.invoke(
#             inputs,
#             config={"recursion_limit": 10},
#         )
#     except BusinessException:
#         raise
#     except Exception:
#         raise BusinessException(message="大模型调用失败，请稍后重试")

#     messages = result.get("messages") or []
#     if not messages:
#         raise BusinessException(message="大模型没有任何返回内容")

#     # 倒序找最后一条有效的 AIMessage，兼容 list 格式 content
#     for message in reversed(messages):
#         if isinstance(message, AIMessage) and message.content:
#             content = message.content
#             if isinstance(content, list):
#                 parts = []
#                 for part in content:
#                     if isinstance(part, dict):
#                         parts.append(part.get("text", ""))
#                     else:
#                         parts.append(str(part))
#                 content = "".join(parts)
#             content = str(content).strip()
#             if content:
#                 return content

#     raise BusinessException(message="大模型没有返回有效回答")
