

To run an agent with one or more limits, pass the limit object in the `limits` argument to a function like `handoff()`, `as_tool()`, `as_solver()` or `run()` (see [Using Agents](agents.qmd#using-agents) for details on the various ways to run agents).

Here we limit an agent we are including as a solver to 500K tokens:

``` python
eval(
    task="research_bench", 
    solver=as_solver(web_surfer(), limits=[token_limit(1024*500)])
)
```

Here we limit an agent `handoff()` to 500K tokens:

``` python
eval(
    task="research_bench", 
    solver=[
        use_tools(
            addition(),
            handoff(web_surfer(), limits=[token_limit(1024*500)]),
        ),
        generate()
    ]
)
```

### Limit Exceeded

Note that when limits are exceeded during an agent's execution, the way this is handled differs depending on how the agent was executed:

-   For agents used via `as_solver()`, if a limit is exceeded then the sample will terminate (this is exactly how sample-level limits work).


-   For agents that are `run()` directly with limits, a limit error is caught and returned in a tuple when every limit in it was passed to `run()` or entered inside the agent. An error that holds any other limit (for example the sample's) propagates up the stack. `run()` without `limits` catches nothing.

    ``` python
    from inspect_ai.agent import run

    state, limit_error = await run(
        agent=web_surfer(), 
        input="What were the 3 most popular movies of 2020?",
        limits=[token_limit(1024*500)]
    )
    if limit_error:
        ...
    ```


-   For tool based agents (`handoff()` and `as_tool()`), if one of the agent's own limits is exceeded then a message to that effect is returned to the model but the *sample continues running*. The agent's own limits are those passed to `handoff()` or `as_tool()`, those entered inside the agent, message limits, and limit errors with no `source` (e.g. a [custom limit](setting-limits.qmd#custom-limit)). If the error holds any other limit (e.g. a sample token limit reached inside the agent), it is not returned to the model. It propagates to the nearest enclosing code that owns all of its limits: another tool based agent, `apply_limits()` with `catch_errors=True`, `run()` with limits, or the sample.

A limit error can hold several limits (see [Limit Errors](setting-limits.qmd#limit-errors)).
