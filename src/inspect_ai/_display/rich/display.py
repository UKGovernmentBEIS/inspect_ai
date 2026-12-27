import contextlib
from dataclasses import dataclass
from typing import Any, AsyncIterator, Callable, Coroutine, Iterator

import anyio
import rich
from rich.console import Console, Group, RenderableType
from rich.live import Live
from rich.panel import Panel
from rich.progress import Progress as RProgress
from rich.table import Table
from typing_extensions import override

from inspect_ai._util._async import run_coroutine, run_main
from inspect_ai._util.constants import CONSOLE_DISPLAY_WIDTH
from inspect_ai._util.platform import running_in_notebook
from inspect_ai.util._display import display_type
from inspect_ai.util._throttle import throttle

from ..core.config import task_config
from ..core.display import (
    TR,
    Display,
    Progress,
    TaskDisplay,
    TaskDisplayMetric,
    TaskProfile,
    TaskResult,
    TaskScreen,
    TaskSpec,
    TaskWithResult,
)
from ..core.footer import task_footer
from ..core.panel import task_panel, task_title, tasks_title
from ..core.progress import (
    RichProgress,
    progress_agent_name,
    progress_description,
    progress_model_name,
    progress_status_icon,
    rich_progress,
)
from ..core.results import task_metric, tasks_results
from ..core.rich import (
    input_screen_capture_suspended,
    input_screen_recording,
    is_vscode_notebook,
    record_console_input,
    rich_initialise,
    rich_theme,
)


@dataclass
class TaskStatus(TaskWithResult):
    progress: RProgress


class RichDisplay(Display):
    def __init__(self) -> None:
        self.total_tasks: int = 0
        self.tasks: list[TaskStatus] = []
        self.progress_ui: RProgress | None = None
        self.parallel = False
        self.live: Live | None = None
        self.screen: RichTaskScreen | None = None
        self.counters: dict[str, str] = {}
        rich_initialise()

    @override
    def print(self, message: str) -> None:
        rich.get_console().print(message, markup=False, highlight=False)

    @override
    @contextlib.contextmanager
    def progress(self, total: int) -> Iterator[Progress]:
        with rich_progress() as progress:
            yield RichProgress(total, progress)

    @override
    def run_task_app(self, main: Callable[[], Coroutine[None, None, TR]]) -> TR:
        if running_in_notebook():
            return run_coroutine(main())
        else:
            return run_main(main)

    @override
    @contextlib.contextmanager
    def suspend_task_app(self) -> Iterator[None]:
        if self.screen is None:
            yield
        else:
            with self.screen.suspend():
                yield

    @override
    @contextlib.asynccontextmanager
    async def task_screen(
        self, tasks: list[TaskSpec], parallel: bool
    ) -> AsyncIterator[TaskScreen]:
        self.total_tasks = len(tasks)
        self.tasks = []
        self.progress_ui = rich_progress()
        self.parallel = parallel
        try:
            with (
                Live(
                    None,
                    console=rich.get_console(),
                    transient=True,
                    auto_refresh=False,
                ) as live,
            ):
                # save reference to live
                screen = RichTaskScreen(live)
                with screen as task_screen:
                    self.live = live
                    self.screen = screen

                    async with anyio.create_task_group() as tg:
                        # update display every second while running
                        tg.start_soon(self._update_display_loop)

                        # let the task screen run
                        try:
                            yield task_screen
                        finally:
                            tg.cancel_scope.cancel()
                            self.screen = None

                # render task results (re-enable live if necessary)
                if not live.is_started:
                    live.start()
                live.transient = False
                live.update(tasks_results(self.tasks), refresh=True)
        finally:
            # clear tasks and progress
            self.total_tasks = 0
            self.tasks = []
            self.progress_ui = None
            self.parallel = False
            self.live = None
            self.screen = None

    @override
    def update_task_count(self, n: int) -> None:
        self.total_tasks += n
        self._update_display()

    @override
    @contextlib.contextmanager
    def task(self, profile: TaskProfile) -> Iterator[TaskDisplay]:
        # for typechekcer
        if self.tasks is None:
            self.tasks = []
        if self.progress_ui is None:
            self.progress_ui = rich_progress()

        status = TaskStatus(profile, None, self.progress_ui)
        self.tasks.append(status)
        self._update_display()
        yield RichTaskDisplay(
            status, show_name=self.parallel, on_update=self._update_display
        )

    @throttle(1)
    def _update_display(self) -> None:
        # These guards are load-bearing: trailing-edge throttle may fire a
        # deferred call after task_screen teardown has nulled these fields.
        if (
            display_type() != "conversation"
            and self.tasks is not None
            and self.tasks
            and self.progress_ui is not None
            and self.live is not None
            and self.live.is_started
        ):
            if self.parallel:
                r = tasks_live_status(
                    self.total_tasks, self.tasks, self.progress_ui, self.counters
                )
            else:
                r = task_live_status(self.tasks, self.progress_ui, self.counters)
            self.live.update(r, refresh=True)

    async def _update_display_loop(self) -> None:
        try:
            while True:
                await anyio.sleep(1)
                self._update_display()
        except Exception:
            pass

    @override
    def display_counter(self, caption: str, value: str) -> None:
        self.counters[caption] = value
        self._update_display()


class RichTaskScreen(TaskScreen):
    def __init__(self, live: Live) -> None:
        self.theme = rich_theme()
        self.live = live
        status_text = "Working" if display_type() == "conversation" else "Task running"
        self.status = self.live.console.status(
            f"[{self.theme.meta} bold]{status_text}...[/{self.theme.meta} bold]",
            spinner="clock",
        )
        self.status_started = False
        self.suspended = False
        self.resume_live = False
        self.resume_status = False
        # input screens open now (all on the event loop's thread)
        self._input_screen_depth = 0
        # widths those screens asked for, and the console's width without them
        self._input_screen_widths: list[int] = []
        self._full_width = live.console.width

    def __exit__(self, *excinfo: Any) -> None:
        self._stop_status()

    def _start_status(self) -> None:
        self.status.start()
        self.status_started = True

    def _stop_status(self) -> None:
        self.status.stop()
        self.status_started = False

    @contextlib.contextmanager
    def suspend(self) -> Iterator[None]:
        """Clear live rendering while other output goes to the terminal.

        A child process (e.g. a Docker image build during sandbox setup)
        writes to the inherited terminal descriptors, which Rich cannot
        redirect. The task display and the mini-status are cleared first and
        drawn again below that output afterwards, however the block ends. An
        input screen that closes meanwhile selects which of them come back.
        A notebook is left as it is: other output does not draw over its
        output widget, and stopping the Live would close that widget.
        """
        if self.suspended or self.live.console.is_jupyter:
            yield
            return

        self.resume_live = self.live.is_started
        self.resume_status = self.status_started
        renderable = self.live.renderable
        # Live.stop() sets this to "visible" for its last render
        overflow = self.live.vertical_overflow
        if self.status_started:
            self._stop_status()
        if self.live.is_started:
            # a blank render first, so that the restart does not move the
            # cursor up over the lines written meanwhile
            self.live.update("", refresh=True)
            self.live.stop()
        self.suspended = True
        try:
            yield
        finally:
            self.suspended = False
            self.live.vertical_overflow = overflow
            if self.resume_live:
                self.live.start()
                self.live.update(renderable, refresh=True)
            if self.resume_status:
                self._start_status()

    def _clear_for_input(self) -> None:
        self.live.update("", refresh=True)
        self._stop_status()
        if self.suspended:
            # If setup ends first, only the input screen should resume rendering.
            self.resume_live = False
            self.resume_status = False
        elif self.live.is_started and not self.live.console.is_jupyter:
            # An async prompt yields to the display loop while awaiting input.
            overflow = self.live.vertical_overflow
            self.live.stop()
            self.live.vertical_overflow = overflow

    def _resume_after_input(self, transient: bool) -> None:
        # disable cursor while not collecting input (on the same output as
        # the live display, which shows it again when it stops)
        self.live.console.show_cursor(False)

        # while suspended, start nothing until the suspension ends
        if self.suspended:
            self.resume_live = transient
            self.resume_status = not transient

        # if transient then disable live updates entirely
        elif transient is False and self.live.is_started:
            self.live.stop()

        # otherwise make sure they are enabled
        elif transient is True and not self.live.is_started:
            self.live.start()

        # if not transient then display mini-status
        if not transient and not self.suspended:
            self._start_status()

    def _apply_input_width(self) -> None:
        self.live.console.width = min([self._full_width, *self._input_screen_widths])

    @override
    @contextlib.contextmanager
    def input_screen(
        self,
        header: str | None = None,
        transient: bool | None = None,
        width: int | None = None,
        record_event: bool = True,
    ) -> Iterator[Console]:
        # determine transient based on trace mode
        if transient is None:
            transient = display_type() != "conversation"

        # An async prompt yields while it waits, so another input screen can open
        # meanwhile. The task display stays down until the last of them closes.
        self._input_screen_depth += 1
        try:
            if self._input_screen_depth == 1:
                self._clear_for_input()

            with input_screen_capture_suspended(self.live.console):
                # show cursor for input
                self.live.console.show_cursor(True)

                # set width
                if width:
                    if not self._input_screen_widths:
                        self._full_width = self.live.console.width
                    self._input_screen_widths.append(width)
                    self._apply_input_width()

                try:
                    # record console activity for event
                    with input_screen_recording(self.live.console, record_event):
                        # print header if requested
                        if header:
                            style = f"{rich_theme().meta} bold"
                            self.live.console.rule(
                                f"[{style}]{header}[/{style}]", style="black"
                            )
                            self.live.console.print("")

                        # yield the console
                        with record_console_input():
                            yield self.live.console

                finally:
                    # print one blank line
                    self.live.console.print("")

                    # reset width
                    if width:
                        self._input_screen_widths.remove(width)
                        self._apply_input_width()

        finally:
            self._input_screen_depth -= 1
            if self._input_screen_depth == 0:
                self._resume_after_input(transient)


class RichTaskDisplay(TaskDisplay):
    def __init__(
        self,
        status: TaskStatus,
        show_name: bool,
        on_update: Callable[[], None] | None = None,
    ) -> None:
        self.status = status
        model = progress_model_name(self.status.profile.model)
        agent = progress_agent_name(self.status.profile.agent)
        description = progress_description(self.status.profile)

        def task_status() -> str:
            return progress_status_icon(self.status.result)

        self.p = RichProgress(
            total=self.status.profile.steps,
            progress=self.status.progress,
            description=f"{description.markup}",
            agent=f"{agent.markup} " if agent.plain else "",
            model=f"{model.markup} ",
            status=task_status,
            on_update=on_update,
        )

    @override
    @contextlib.contextmanager
    def progress(self) -> Iterator[Progress]:
        yield self.p

    @override
    def sample_complete(self, complete: int, total: int) -> None:
        self.p.update_count(complete, total)

    @override
    def update_metrics(self, metrics: list[TaskDisplayMetric]) -> None:
        if len(metrics) > 0:
            self.p.update_score(task_metric(metrics))

    @override
    def complete(self, result: TaskResult) -> None:
        self.status.result = result
        self.p.complete()


def task_live_status(
    tasks: list[TaskStatus], progress: RProgress, counters: dict[str, str]
) -> RenderableType:
    theme = rich_theme()

    # the panel contents
    config = task_config(tasks[0].profile, style=theme.light)

    # the panel
    return task_panel(
        profile=tasks[0].profile,
        show_model=len(tasks) == 1,
        body=Group("", progress),
        subtitle=config,
        footer=task_footer(counters, theme.light),
        log_location=None,
    )


def tasks_live_status(
    total_tasks: int,
    tasks: list[TaskStatus],
    progress: RProgress,
    counters: dict[str, str],
) -> RenderableType:
    # rendering context
    theme = rich_theme()
    console = rich.get_console()
    width = CONSOLE_DISPLAY_WIDTH if is_vscode_notebook(console) else None

    # Only count the last task per task_id (retries supersede earlier attempts)
    last_by_id: dict[str, TaskStatus] = {}
    for task in tasks:
        last_by_id[task.profile.task_id] = task
    completed = sum(1 for task in last_by_id.values() if task.result is not None)

    # get config
    config = task_config(tasks[0].profile, generate_config=False, style=theme.light)

    # build footer table
    footer_table = Table.grid(expand=True)
    footer_table.add_column()
    footer_table.add_column(justify="right")
    footer = task_footer(counters, theme.light)
    footer_table.add_row()
    footer_table.add_row(footer[0], footer[1])

    # build a layout table
    layout_table = Table.grid(expand=True)
    layout_table.add_column()
    layout_table.add_row(config)
    if config:
        layout_table.add_row("")
    layout_table.add_row(progress)
    layout_table.add_row(footer_table)

    # create panel w/ title
    panel = Panel(
        layout_table,
        title=f"[bold][{theme.meta}]{tasks_title(completed, total_tasks)}[/{theme.meta}][/bold]",
        title_align="left",
        width=width,
        expand=True,
    )
    return panel


def task_no_ansi(profile: TaskProfile) -> str:
    theme = rich_theme()
    message = f"Running task {task_title(profile, True)}"
    config = task_config(profile, style=theme.light)
    if config:
        message = f"{message} (config: {config})"
    return f"{message}...\n"
