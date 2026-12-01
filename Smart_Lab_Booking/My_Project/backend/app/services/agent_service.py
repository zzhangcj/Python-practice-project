from langgraph.prebuilt import ToolNode, tools_condition
from langgraph.graph import MessagesState, StateGraph, START
from app.common.exceptions import BusinessException
from app.config import settings
from langchain_openai import ChatOpenAI
from sqlalchemy.orm import Session
from langchain_core.messages import HumanMessage, SystemMessage, AIMessage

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
只有用户新消息明确确认，比如【确认】【确认预约】【就这样预约】【是】，才允许调用 create_lab_reservation。
预约的时候必须调用create_lab_reservation。
调用成功后，可以说：已提交，请等待管理员审核。
如果工具返回错误，直接把错误告诉用户。

禁止事项：
禁止在用户确认前提交预约。
禁止编造日期。
禁止编造实验室和设备。
禁止编造单号。
禁止输出工具原始 JSON。
禁止输出思考过程。
禁止续写预约成功剧情。
"""


def build_agent(db: Session, current_user: User):
    tools = agent_tools.build_tools(db, current_user)
    llm = ChatOpenAI(
        api_key=settings.LLM_API_KEY,
        base_url=settings.LLM_BASE_URL,
        model=settings.LLM_MODEL,
        temperature=0,
    ).bind_tools(tools)

    def agent_node(state: MessagesState):
        response = llm.invoke(state["messages"])
        return {"messages": [response]}

    graph = StateGraph(MessagesState)
    graph.add_node("agent", agent_node)  # 调用大模型的节点
    graph.add_node("tools", ToolNode(tools))  # tool_call的节点
    graph.add_edge(START, "agent")  # 流程的起点
    graph.add_conditional_edges("agent", tools_condition)  # 看有无tool_call
    graph.add_edge("tools", "agent")  # 让agent看tool的调用结果
    return graph.compile()


def run_agent(db: Session, current_user: User, data: ChatRequest):
    """大模型对话"""
    if not data.messages:
        raise BusinessException(message="对话内容为空")
    history = []
    for message in data.messages:
        if message.role == "user" and message.content.strip():
            history.append(HumanMessage(content=message.content.strip()))
        elif message.role == "assistant" and message.content.strip():
            history.append(AIMessage(content=message.content.strip()))
    if not history:
        raise BusinessException(message="请输入您要对话的内容")

    agent = build_agent(db, current_user)
    try:
        result = agent.invoke(
            {"messages": [SystemMessage(content=SYSTEM_PROMPT), *history]},
            config={"recursion_limit": 10},
        )  # 设置对话循环的上限是10轮
    except BusinessException:
        raise
    except Exception:
        raise BusinessException(message="大模型调用失败，请稍后重试")

    messages = result.get("messages") or []
    if not messages:
        raise BusinessException(message="大模型没有任何返回内容")
    for message in reversed(messages):
        if isinstance(message, AIMessage) and message.content.strip():
            content = message.content.strip()
            if isinstance(content, list):
                content = "".join(
                    part.get("text", "") if isinstance(part, dict) else str(part)
                    for part in content
                )
            if str(content).strip():
                return str(content).strip()
