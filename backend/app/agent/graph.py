from langchain_ollama import ChatOllama
from langgraph.checkpoint.memory import MemorySaver
from langgraph.prebuilt import create_react_agent

from app.agent.state import ASSISTANT_PROMPT
from app.config import OLLAMA_BASE_URL, OLLAMA_MODEL, OLLAMA_REASONING, TAVILY_API_KEY
from app.tools import query_community_database, tavily_tool


def build_llm(*, reasoning: bool | None = None) -> ChatOllama:
    """建立 Ollama 對話模型；預設依 OLLAMA_REASONING 關閉思考模式以降低延遲。"""
    return ChatOllama(
        model=OLLAMA_MODEL,
        base_url=OLLAMA_BASE_URL,
        temperature=0,
        reasoning=OLLAMA_REASONING if reasoning is None else reasoning,
    )


def build_agent():
    """單一 ReAct Agent：同時掛載社區資料庫與聯網搜尋工具，減少多餘路由延遲。"""
    tools = [query_community_database]
    if TAVILY_API_KEY:
        tools.append(tavily_tool)
    return create_react_agent(
        model=build_llm(),
        tools=tools,
        prompt=ASSISTANT_PROMPT,
        checkpointer=MemorySaver(),
        name="Community_Assistant",
    )
