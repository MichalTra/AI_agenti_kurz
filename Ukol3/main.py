import asyncio

from pydantic import BaseModel
from typing import Annotated
from typing_extensions import TypedDict

from langgraph.graph import StateGraph
from langgraph.graph.message import add_messages

from claude_agent_sdk import tool, ClaudeAgentOptions, ClaudeSDKClient, ResultMessage, create_sdk_mcp_server
from claude_agent_sdk import HookMatcher

import requests


default_headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 6.1; WOW64; rv:50.0) Gecko/20100101 Firefox/50.0'}
retry_time = 1

max_iter = 3


class Plan(BaseModel):
    steps: list[str]


class Progress(BaseModel):
    is_ok: bool
    explanation: str


class State(TypedDict):
    original_task: str     # the task given by the user
    plan: Plan             # plan to solve the problem
    step: int              # current step of the plan (to solve the problem)
    iteration: int         # current iteration within the given step
    next_step: int
    next_iteration: int
    repeat: bool           # is this a repeated attempt to plan and solve the task
    messages: Annotated[list, add_messages] # chat history / solving history
    current_position: str  # current position within the code (what is going on)
    eval_result_next_step: str


def history_to_text(messages) -> str:
    return "\n\n".join(f"{m.type.upper()}: {m.content}" for m in messages)


async def call_ai(system_prompt: str, prompt: str, output_format: BaseModel, mcp: object=None, qa_log: list | None=None) -> object:
    """Code to call the AI"""
    # The AI is supposed to make decisions, but not edit/modify anything -> disable all tools that can do harm
    # WebSearch disabled, as I want the code to search web only using a python routine
    disallowed_tools=['Bash','CronCreate','CronDelete','CronList','Edit','Write','PowerShell','PowerShell','EnterWorktree','ExitWorktree','NotebookEdit','WebSearch','WebFetch','AskUserQuestion']

    options_dict = {'disallowed_tools': disallowed_tools}
    if system_prompt is not None:
        options_dict['system_prompt'] = system_prompt
    if output_format is not None:
        options_dict['output_format'] = {"type": "json_schema", "schema": output_format.model_json_schema()}
    if mcp is not None:
        options_dict['mcp_servers']={mcp['name']: mcp['server']}
        options_dict['allowed_tools']=mcp['tools']
    
    options_dict['model'] = 'claude-haiku-5-5'
    options_dict['thinking'] = {"type": "disabled"}
    options_dict['max_turns'] = 10   # limit maximum number of tool uses

    if qa_log is not None:
        async def log_question(input_data, tool_use_id, context):
            question = input_data['tool_input']['question']
            resp = input_data.get('tool_response')
            if isinstance(resp, dict):            # MCP result -> pull the text out of the content blocks
                resp = resp.get('content', resp)
            answer = ' '.join(b.get('text', '') for b in resp) if isinstance(resp, list) else str(resp)
            qa_log.append(("assistant", question))
            qa_log.append(("user", answer))
            return {}                              # don't change anything, just observe

        options_dict['hooks'] = {
            'PostToolUse': [HookMatcher(matcher='mcp__tools__ask_for_details', hooks=[log_question])]
        }    

    options = ClaudeAgentOptions(**options_dict)

    async with ClaudeSDKClient(options=options) as client:
        await client.query(prompt)
        async for message in client.receive_response():
            # if (message.tool_calls is not None) and (len(message.tool_calls) > 0):
                
            if isinstance(message, ResultMessage):

                # print(f'Total cost USD: {message.total_cost_usd}')
                # print(message.model_usage)    # It seems that the default settings is combining sonnet-5 and haiku-4-5
                
                if output_format is not None:
                    output_format.model_validate(message.structured_output)
                # print(message)
                return message


@tool(name='get_page', description='Get html code of a page to allow simple web search', input_schema={"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]})
async def get_page(args) -> dict:
    """Load page code"""
    url = args["url"]

    for attempt in range(2):
        try:
            # requests is blocking -> run it in a thread so the event loop isn't frozen
            page = await asyncio.to_thread(requests.get, url, headers=default_headers, timeout=10)
            if page.status_code == 200:
                return {"content": [{"type": "text", "text": page.text[0:min(20000, len(page.text))]}]}  # do not return the whole page as the context window may not be sufficient - expect that the page top contains all the most relavant information
            print(f'Page {url} failed to load - status {page.status_code}')
        except Exception as e:
            print(f'Unable to load page {url}: {e}')
        await asyncio.sleep(retry_time)
    return {"content": [{"type": "text", "text": f"Error! Unable to load page {url}"}], "is_error": True}


@tool(name='ask_for_details', description='Ask user for details or for clarification of his request', input_schema={"type": "object", "properties": {"question": {"type": "string"}}, "required": ["question"]})
async def ask_for_details(args) -> dict:
    """Ask user for details / request clarification"""
    # using LangGraph's interrupt is difficult to setup in combination with MCP server -> using input
    answer = await asyncio.to_thread(input, args['question'] + '\n> ')
    return {"content": [{"type": "text", "text": answer}]}
    # IMPORTANT: the answer of the tool call is provided to the agent, but not included
    # in the messages as a user's answer. That has some nasty consequences - the answer
    # is never processed as coming from the user -> using hook to correct it
    # It is a consequence of design decision - I have the human in the loop as a MCP tool, not a node


# Create an SDK MCP server (within the process)
server = create_sdk_mcp_server(
    name="tools",
    version="1.0.0",
    tools=[get_page, ask_for_details]
)

mcp = {'name': 'tools', 'server': server, 'tools': ['mcp__tools__get_page', 'mcp__tools__ask_for_details']}
            

async def planner_agent(state: State):
    """Agent responsible for planning"""
    system_message = 'Analyze the task from the user and provide a step-by-step plan of solving the task. Return the individual steps in the correct order. Do not solve the problem yet, only outline the steps for solution. Do not use any tools yet. You do not have a direct web search tools available. However, you may get a html code through the get_page tool and parse it.'
    structured_output = Plan

    message = await call_ai(system_prompt=system_message, prompt=history_to_text(state['messages']), output_format=structured_output)
    plan = Plan.model_validate(message.structured_output)
    return {'step': 0,
            'iteration': 0,
            'next_step': 0,
            'next_iteration': 0,
            'current_position': 'planning',
            'plan': plan,
            'messages': [("assistant", ', '.join([f"\"{x}\"" for x in plan.steps]))]}  # append chat history


async def solver_agent(state: State):
    """Agent responsible for solving"""
    step = state['step'] if 'next_step' not in state.keys() else state['next_step']
    iteration = state['iteration'] if 'next_iteration' not in state.keys() else state['next_iteration']

    system_message = f'Perform a step in solving the given problem. Do only the one step, do not attempt solving all the tasks ahead. Web search is only available through getting and parsing the html code. If you need any information from the user, use the ask_for_details tool. The current step to do is: {state["plan"].steps[step]}'

    qa = []
    message = await call_ai(system_prompt=system_message, prompt=history_to_text(state['messages']), output_format=None, mcp=mcp, qa_log=qa)

    result = message.result if message.result is not None else 'No result - probably an error'

    return {'step': step,            # write it to be included in event.values in the reporting step
            'iteration': iteration,  # write it to be included in event.values in the reporting step
            'current_position': 'solving',
            'messages': qa + [("assistant", result)]}  # append chat history


async def eval_agent(state: State):
    """Agent responsible for evaluation"""
    system_message = f'Your task is to evaluate the progress previously achieved in solving the problem. The problem is solved in steps. Do not act, do not try to fill the missing parts, do not search for tools or check their availability - tools are deliberately disabled in this part of code. Only say if the progress in solving the problem is OK or not and briefly explain why. The actual step is {state["plan"].steps[state["step"]]}'
    structured_output = Progress

    message = await call_ai(system_prompt=system_message, prompt=history_to_text(state['messages']), output_format=structured_output)
    output = Progress.model_validate(message.structured_output)

    step = state['step']
    iteration = state['iteration']
    repeat = state['repeat'] if 'repeat' in state.keys() else False
    next_step = step
    next_iteration = iteration

    if output.is_ok:
        # success -> proceed to next step
        if step < len(state['plan'].steps)-1:
            next_step += 1
            next_iteration = 0
            eval_result_next_step = 'solver_agent'
        # final success -> terminate the code successfully
        else:
            eval_result_next_step = 'final'
    else:
        # fail -> try once more
        if iteration + 1 < max_iter:
            next_iteration += 1
            eval_result_next_step = 'solver_agent'
        # fail for the last time -> try once more from the planning phase (loosing all the progress in the context is a pitty)
        else:
            if 'repeat' in state.keys() and state['repeat']:
                raise RuntimeError('Did not achieve the goal even after re-planning the job')
            repeat = True
            eval_result_next_step = 'planner_agent'
            # next_step and next_iteration will be set to 0 by planner_agent

    return {'step': step,
            'iteration': iteration,
            'next_step': next_step,
            'next_iteration': next_iteration,
            'current_position': 'evaluating',
            'eval_result_next_step': eval_result_next_step,
            'repeat': repeat,
            'messages': [("assistant", f'The current task {state["plan"].steps[state["step"]]} ... IS {"DONE" if output.is_ok else "NOT FULLY SOLVED YET"} as {output.explanation}')]}


def router_function(state: State):
    """Router function selects the next step, but does not affect the state in any way
    I move the logic into eval_agent, so this function only applies its result
    """
    return state['eval_result_next_step']


def final(state: State):
    return {'step': state['step'],
            'iteration': state['iteration'],
            'current_position': 'finalizing',
            'messages': [("assistant", 'DONE')]}


async def main(user_prompt: str):

    graph_builder = StateGraph(State)
    graph_builder.add_node('planner_agent', planner_agent)
    graph_builder.add_node('solver_agent', solver_agent)
    graph_builder.add_node('eval_agent', eval_agent)
    graph_builder.add_node('final', final)

    graph_builder.set_entry_point('planner_agent')
    graph_builder.add_edge('planner_agent', 'solver_agent')
    graph_builder.add_edge('solver_agent', 'eval_agent')
    graph_builder.add_conditional_edges('eval_agent', router_function, {'solver_agent': 'solver_agent', 'final': 'final', 'planner_agent': 'planner_agent'})
    graph_builder.set_finish_point('final')

    graph = graph_builder.compile()

    png_bytes = graph.get_graph().draw_mermaid_png()
    with open("graph.png", "wb") as f:
        f.write(png_bytes)

    async for event in graph.astream({"messages": ("user", user_prompt)}):
        for value in event.values():
            print(f'=== Step {value["step"]} Iteration {value["iteration"]} ({value["current_position"]}): === \n {value["messages"][-1][1]}')


if __name__ == '__main__':
    asyncio.run(main(user_prompt='Find numbers between 20000 and 21000 which are divisable by 6, 7, 8 and 9 at the same time'))  # 20160 and 20664
    # asyncio.run(main(user_prompt='Use web search and find me some interesting news from the world'))
    # asyncio.run(main(user_prompt='Ask me for my favourite color and tell me five objects having that color'))


