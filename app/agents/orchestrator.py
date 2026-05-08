"""
Agent Orchestrator — Multi-agent pipeline execution.

Three execution modes:
  sequential  → Agent A output feeds Agent B input, chain-style
  parallel    → All agents run concurrently, outputs aggregated
  debate      → Multiple agents generate answers, a Judge picks the best

Each agent is just an LLM call through the gateway — so all caching,
routing, rate limiting, and cost tracking applies automatically.

This is the foundation for building agent swarms.
"""
import asyncio
import time
from typing import Optional
import redis.asyncio as aioredis

from app.models import (
    AgentConfig, AgentPipelineRequest, AgentPipelineResponse,
    AgentResult, AgentRole, GatewayRequest, Message, APIKeyInfo
)
from app.routing.router import SmartRouter
from app.routing.circuit_breaker import CircuitBreaker
from app.cache.redis_cache import ResponseCache


# Default system prompts for each agent role
ROLE_SYSTEM_PROMPTS = {
    AgentRole.RESEARCHER: (
        "You are a research specialist. Your job is to gather comprehensive, accurate information "
        "on the given topic. Be thorough, cite key facts, and organize your findings clearly. "
        "Focus on breadth — cover all relevant angles."
    ),
    AgentRole.ANALYST: (
        "You are an analytical specialist. Given research or data, extract key insights, "
        "identify patterns, assess implications, and highlight what matters most. "
        "Be precise and evidence-based. Avoid speculation."
    ),
    AgentRole.WRITER: (
        "You are a skilled writer. Transform the provided information or analysis into "
        "clear, engaging, well-structured prose appropriate for the requested format. "
        "Prioritize clarity and readability."
    ),
    AgentRole.CRITIC: (
        "You are a critical reviewer. Evaluate the provided content for accuracy, logic, "
        "completeness, and quality. Identify weaknesses, gaps, and areas for improvement. "
        "Be constructive but honest."
    ),
    AgentRole.JUDGE: (
        "You are an impartial judge. You will be given multiple responses to the same question. "
        "Evaluate each on accuracy, completeness, and quality. "
        "Select the BEST response and explain why. Output ONLY: BEST: [response number] then your reasoning."
    ),
    AgentRole.CUSTOM: "",
}


class AgentOrchestrator:

    def __init__(self, redis_client: aioredis.Redis):
        self.redis = redis_client
        self.router = SmartRouter(redis_client)
        self.cache = ResponseCache(redis_client)

    async def _run_single_agent(
        self,
        agent: AgentConfig,
        input_context: str,
        api_key_info: APIKeyInfo,
    ) -> AgentResult:
        """Run one agent and return its result."""
        system_prompt = agent.system_prompt or ROLE_SYSTEM_PROMPTS.get(agent.role, "")
        agent_name = agent.name or agent.role.value

        # Build the request for this agent
        messages = []
        if system_prompt:
            messages.append(Message(role="system", content=system_prompt))
        if input_context:
            messages.append(Message(role="user", content=f"Context:\n{input_context}"))
        messages.append(Message(role="user", content=f"Task: {agent.task}"))

        request = GatewayRequest(
            model=agent.model,
            messages=messages,
            max_tokens=agent.max_tokens,
            temperature=0.7,
            tools=agent.tools,
        )

        # Route through the gateway (gets caching, routing, cost tracking)
        start = time.monotonic()
        provider, model = await self.router.select(request, api_key_info)
        request_with_model = request.model_copy(update={"model": model})

        response = await provider.complete(request_with_model)

        output = response.choices[0].message.content if response.choices else ""

        return AgentResult(
            agent_name=agent_name,
            output=output,
            tokens_used=response.usage.total_tokens if response.usage else 0,
            cost_usd=response.cost_usd,
            provider_used=response.provider_used or provider.name,
        )

    async def run_sequential(
        self,
        pipeline: AgentPipelineRequest,
        api_key_info: APIKeyInfo,
    ) -> AgentPipelineResponse:
        """
        Run agents in sequence. Each agent receives:
        - The original context
        - All previous agents' outputs
        This creates a chain where each agent builds on the last.
        """
        results: list[AgentResult] = []
        accumulated_context = pipeline.context or ""

        for agent in pipeline.agents:
            # Pass all previous outputs as context
            if results:
                prev_outputs = "\n\n".join([
                    f"[{r.agent_name} output]:\n{r.output}"
                    for r in results
                ])
                context = f"{accumulated_context}\n\n{prev_outputs}" if accumulated_context else prev_outputs
            else:
                context = accumulated_context

            result = await self._run_single_agent(agent, context, api_key_info)
            results.append(result)

        final_output = results[-1].output if results else ""
        return self._build_response(results, final_output, "sequential")

    async def run_parallel(
        self,
        pipeline: AgentPipelineRequest,
        api_key_info: APIKeyInfo,
    ) -> AgentPipelineResponse:
        """
        Run all agents concurrently. All receive the same input context.
        Results are aggregated into a structured summary.
        Useful for: getting multiple perspectives, parallel research tasks.
        """
        context = pipeline.context or ""

        tasks = [
            self._run_single_agent(agent, context, api_key_info)
            for agent in pipeline.agents
        ]

        results = await asyncio.gather(*tasks, return_exceptions=True)

        # Filter out any failures (exceptions become error messages)
        clean_results = []
        for i, r in enumerate(results):
            if isinstance(r, Exception):
                clean_results.append(AgentResult(
                    agent_name=pipeline.agents[i].name or pipeline.agents[i].role.value,
                    output=f"[Agent failed: {str(r)}]",
                    tokens_used=0,
                    cost_usd=0.0,
                    provider_used="none",
                ))
            else:
                clean_results.append(r)

        # Aggregate outputs into a structured final response
        final_output = "\n\n".join([
            f"## {r.agent_name}\n{r.output}"
            for r in clean_results
        ])
        return self._build_response(clean_results, final_output, "parallel")

    async def run_debate(
        self,
        pipeline: AgentPipelineRequest,
        api_key_info: APIKeyInfo,
    ) -> AgentPipelineResponse:
        """
        Debate mode:
        1. All agents (except last) answer independently in parallel
        2. A Judge agent evaluates all answers and picks the best

        The last agent in the pipeline should have role=JUDGE.
        If not, a default judge is added automatically.
        """
        context = pipeline.context or ""

        # Run all non-judge agents in parallel
        debaters = [a for a in pipeline.agents if a.role != AgentRole.JUDGE]
        judge_config = next(
            (a for a in pipeline.agents if a.role == AgentRole.JUDGE),
            AgentConfig(role=AgentRole.JUDGE, task="Select the best response from the debate."),
        )

        # Run debaters in parallel
        debate_tasks = [
            self._run_single_agent(agent, context, api_key_info)
            for agent in debaters
        ]
        debate_results = await asyncio.gather(*debate_tasks, return_exceptions=True)

        clean_debate = []
        for i, r in enumerate(debate_results):
            if not isinstance(r, Exception):
                clean_debate.append(r)

        # Build judge context from all debate outputs
        numbered_responses = "\n\n".join([
            f"Response {i+1} (from {r.agent_name}):\n{r.output}"
            for i, r in enumerate(clean_debate)
        ])
        judge_context = f"Question/Task: {context}\n\n{numbered_responses}"

        # Run judge
        judge_result = await self._run_single_agent(judge_config, judge_context, api_key_info)

        all_results = list(clean_debate) + [judge_result]
        return self._build_response(all_results, judge_result.output, "debate")

    async def run(
        self,
        pipeline: AgentPipelineRequest,
        api_key_info: APIKeyInfo,
    ) -> AgentPipelineResponse:
        """Entry point — routes to the correct execution mode."""
        if pipeline.mode == "sequential":
            return await self.run_sequential(pipeline, api_key_info)
        elif pipeline.mode == "parallel":
            return await self.run_parallel(pipeline, api_key_info)
        elif pipeline.mode == "debate":
            return await self.run_debate(pipeline, api_key_info)
        else:
            raise ValueError(f"Unknown pipeline mode: {pipeline.mode}")

    def _build_response(
        self,
        results: list[AgentResult],
        final_output: str,
        mode: str,
    ) -> AgentPipelineResponse:
        total_cost = sum(r.cost_usd for r in results)
        total_tokens = sum(r.tokens_used for r in results)
        return AgentPipelineResponse(
            final_output=final_output,
            agent_results=results,
            total_cost_usd=round(total_cost, 8),
            total_tokens=total_tokens,
            mode_used=mode,
        )
