import contextlib
from asyncio import CancelledError
from typing import (
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    ClassVar,
    Generic,
    Iterator,
    cast,
)

import anyio
import anyio.from_thread
import rich
from rich.console import Console, RenderableType
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.css.query import NoMatches
from textual.events import Print
from textual.widget import Widget
from textual.widgets import RichLog, TabbedContent, TabPane
from textual.widgets.tabbed_content import ContentTabs
from textual.worker import Worker, WorkerState
from typing_extensions import override

from inspect_ai._display.core.textual import textual_enable_mouse_support
from inspect_ai._util.html import as_html_id
from inspect_ai.log._samples import active_samples

from ...util._panel import InputPanel
from ..core.config import task_config
from ..core.display import (
    TP,
    TR,
    TaskDisplay,
    TaskProfile,
    TaskScreen,
    TaskSpec,
    TaskWithResult,
)
from ..core.footer import task_footer
from ..core.panel import task_title, tasks_title
from ..core.rich import (
    input_screen_capture_suspended,
    input_screen_recording,
    record_console_input,
    rich_initialise,
    rich_theme,
)
from .theme import inspect_dark, inspect_light
from .widgets.console import ConsoleView
from .widgets.footer import AppFooter
from .widgets.samples import SamplesView
from .widgets.scan import ScanView
from .widgets.tasks import TasksView
from .widgets.titlebar import AppTitlebar

_flow_content: RenderableType | None = None


def set_flow_content(content: RenderableType) -> None:
    """Set content to display in a "Flow" tab when the app starts.

    Internal integration point for Inspect Flow; not intended for general use.
    """
    global _flow_content
    _flow_content = content


class TaskScreenResult(Generic[TR]):
    def __init__(
        self,
        value: TR | BaseException,
        tasks: list[TaskWithResult],
        output: list[str],
        warnings: list[str],
    ) -> None:
        self.value = value
        self.tasks = tasks
        self.output = output
        self.warnings = warnings


class TaskScreenApp(App[TR]):
    CSS_PATH = "app.tcss"

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding(
            "ctrl+c",
            "quit",
            "Interrupt",
            tooltip="Interrupt the app and return to the command prompt.",
            show=False,
            priority=True,
        )
    ]

    def __init__(self) -> None:
        # call super
        super().__init__()

        # worker and output
        self._worker: Worker[TR] | None = None
        self._error: BaseException | None = None
        self._output: list[str] = []
        self._warnings: list[str] = []

        # task screen
        self._total_tasks = 0
        self._parallel = False
        self._tasks: list[TaskWithResult] = []
        self._counters: dict[str, str] = {}

        # all tasks processed by app
        self._app_tasks: list[TaskWithResult] = []

        # the open suspension shared by overlapping suspend_app() calls
        self._suspension: contextlib.AbstractContextManager[None] | None = None
        self._suspension_count = 0

        # enable rich hooks
        rich_initialise()

    def _watch_app_focus(self, focus: bool) -> None:
        super()._watch_app_focus(focus)

        if focus and self.app._driver:  # noqa: SLF001  # textual has no public accessor for the app driver; without re-enabling mouse support on it, mouse input is lost in VS Code
            textual_enable_mouse_support(self.app._driver)  # noqa: SLF001  # textual has no public accessor for the app driver; without re-enabling mouse support on it, mouse input is lost in VS Code

    def run_app(self, main: Callable[[], Awaitable[TR]]) -> TaskScreenResult[TR]:
        self._worker = self.run_worker(main(), start=False, exit_on_error=False)

        # run the app
        self.run()

        # determine result value
        if self.return_value is not None:
            value: TR | BaseException = self.return_value
        elif self._error is not None:
            value = self._error
        else:
            value = CancelledError()

        # return result w/ output
        return TaskScreenResult(
            value=value,
            tasks=self._app_tasks,
            output=self._output,
            warnings=self._warnings,
        )

    async def on_load(self) -> None:
        # events used to synchronise loading
        self._on_load_app = anyio.Event()
        self._on_app_loaded = anyio.Event()

        # run the workers
        self.workers.start_all()

        # wait until we are given the signal to load
        # if the worker completes in the meantime then there was an error during
        # initialisation, in that case return early, which will enable delivery of
        # the worker error event and standard exit control flow
        while not self._on_load_app.is_set():
            if len(self.workers._workers) == 0:  # noqa: SLF001  # dec-17-2026 baseline
                return
            await anyio.sleep(0.1)

    @contextlib.contextmanager
    def suspend_app(self) -> Iterator[None]:
        """Suspend the app while the block runs.

        Overlapping calls (a sandbox setup in one task, an input screen in
        another) share one suspension, which ends when the last of them
        exits. Textual resumes the terminal driver only when its suspended
        block returns normally, so the suspension is always ended normally and
        an error or cancellation (a failed sandbox setup, which the task's
        attempt recovers from) propagates after the app has resumed.
        """
        # suspend only if the app is already loaded
        # (otherwise its not yet displayed )
        if not self._on_app_loaded.is_set():
            yield
            return

        if self._suspension_count == 0:
            suspension = self.app.suspend()
            suspension.__enter__()
            self._suspension = suspension
        self._suspension_count += 1
        try:
            yield
        finally:
            self._suspension_count -= 1
            if self._suspension_count == 0:
                ending, self._suspension = self._suspension, None
                assert ending is not None
                ending.__exit__(None, None, None)
                self.app.refresh(repaint=True)

    # exit the app when the worker terminates
    def on_worker_state_changed(self, event: Worker.StateChanged) -> None:
        if event.worker.state == WorkerState.ERROR:
            self._error = event.worker.error
            self.exit(None, 1)
        elif event.worker.state == WorkerState.CANCELLED:
            self._error = CancelledError()
            self.exit(None, 1)
        elif event.worker.state == WorkerState.SUCCESS:
            self.exit(event.worker.result)

    # notification that a new top level set of tasks are being run
    @contextlib.asynccontextmanager
    async def task_screen(
        self, tasks: list[TaskSpec], parallel: bool
    ) -> AsyncIterator[TaskScreen]:
        # set the total first: a task added while the app loads adds to it
        self._total_tasks = len(tasks)

        # indicate its time to load then wait on the load
        self._on_load_app.set()
        await self._on_app_loaded.wait()

        # reset state
        self._tasks = []
        self._parallel = parallel

        # clear existing task progress
        tasks_view = self.query_one(TasksView)
        tasks_view.init_tasks(tasks)

        # update display
        self.update_display()

        # force repaint
        self.refresh(repaint=True)

        # enable mouse support (this broke in textual 2.0 when running in VS Code
        # however is fixed in textual 2.1)
        assert self.app._driver  # noqa: SLF001  # textual has no public accessor for the app driver; without re-enabling mouse support on it, mouse input is lost in VS Code
        textual_enable_mouse_support(self.app._driver)  # noqa: SLF001  # textual has no public accessor for the app driver; without re-enabling mouse support on it, mouse input is lost in VS Code

        try:
            yield TextualTaskScreen(self)
        finally:
            self._tasks = []
            self._total_tasks = 0
            self._parallel = False

    # notification that a task is running and requires display
    @contextlib.contextmanager
    def task_display(self, profile: TaskProfile) -> Iterator[TaskDisplay]:
        # create and track task
        task = TaskWithResult(profile, None)
        self._app_tasks.append(task)
        self._tasks.append(task)

        # update display
        self.update_display()

        # add task
        try:
            task_view = self.query_one(TasksView)
            task_view.set_display_metrics(
                profile.eval_config.score_display is not False
            )
            yield task_view.add_task(task)
        finally:
            pass

    def update_task_count(self, n: int) -> None:
        # tasks injected into a live (TaskSource-driven) run are new task_ids, so
        # grow the "completed / total" denominator (retries reuse a task_id and
        # are deduped in update_title, so they must not call this)
        self._total_tasks += n
        self.update_display()

    # compose use
    def compose(self) -> ComposeResult:
        yield AppTitlebar()
        yield AppFooter()

        with TabbedContent(id="tabs", initial="tasks"):
            with TabPane("Tasks", id="tasks"):
                yield TasksView()
            with TabPane("Running Samples", id="samples"):
                yield SamplesView()
            with TabPane("Console", id="console"):
                yield ConsoleView()
            with TabPane("Scan", id="scan"):
                yield ScanView()
            if _flow_content is not None:
                with TabPane("Flow", id="flow"):
                    yield RichLog(id="flow-log")

    def on_mount(self) -> None:
        # register and set theme
        self.register_theme(inspect_dark)
        self.register_theme(inspect_light)
        self.theme = "inspect-dark"

        # capture stdout/stderr (works w/ on_print)
        self.begin_capture_print(self)

        # write any flow content to the Flow tab
        if _flow_content is not None:
            self.query_one("#flow-log", RichLog).write(_flow_content)

        # Scan tab starts hidden; revealed by update_display when a
        # scan becomes active. Tab content is composed unconditionally
        # so we can show it later without `add_pane`.
        self.query_one(TabbedContent).hide_tab("scan")

        # handle tab activations
        self.handle_tab_activations()

        # handle console unread
        self.handle_console_unread()

        # update display every second
        self.set_interval(1, self.update_display)

        # indicate that the app is loaded
        self._on_app_loaded.set()

    # update dynamic parts of display
    def update_display(self) -> None:
        try:
            self.update_title()
            self.update_tasks()
            self.update_samples()
            self.update_scan()
            self.update_footer()
            for input_panel in self.query(f".{InputPanel.DEFAULT_CLASSES}"):
                cast(InputPanel, input_panel).update()
        except NoMatches:
            # In Textual <8.x, query_one searches the active screen's DOM.
            # When a modal (e.g. CancelDialog) is active, main app widgets
            # like AppTitlebar and TasksView are not found.
            pass

    def update_scan(self) -> None:
        # avoid importing scan_display at module load time — it's only
        # populated when an eval_set call has a scanner configured
        from inspect_ai._eval.task.scan_display import get_state

        state = get_state()
        if not state.active:
            return
        tabs = self.query_one(TabbedContent)
        # show_tab is idempotent — cheaper than tracking the revealed
        # state ourselves
        tabs.show_tab("scan")

        # samples_total = sum of samples across every task this app has
        # seen × number of scanners. `_app_tasks` is cumulative across
        # task_screen lifecycles, so multi-task eval_set runs aggregate
        # correctly. 0 when no tasks have started yet → ScanView omits
        # the progress bar.
        n_scanners = len(state.spec.scanners) if state.spec else 1
        total_samples = sum(t.profile.samples for t in self._app_tasks)
        samples_total = total_samples * n_scanners

        self.query_one(ScanView).update(samples_total=samples_total)

    # update the header title
    def update_title(self) -> None:
        # determine title
        if self._worker and self._worker.is_cancelled:
            title = "eval interrupted (cancelling running samples...)"
        elif len(self._tasks) > 0:
            if self._parallel:
                # Only count the last task per task_id (retries
                # supersede earlier attempts)
                last_by_id: dict[str, TaskWithResult] = {}
                for task in self._tasks:
                    last_by_id[task.profile.task_id] = task
                completed = sum(
                    1 for task in last_by_id.values() if task.result is not None
                )
                title = f"{tasks_title(completed, self._total_tasks)}"
            else:
                title = f"{task_title(self._tasks[0].profile, show_model=len(self._tasks) == 1)}"
        else:
            title = ""

        # set if required
        header = self.query_one(AppTitlebar)
        if header.title != title:
            header.title = title

    def update_tasks(self) -> None:
        tasks = self.query_one(TasksView)
        if len(self._tasks) > 0:
            tasks.config = task_config(
                self._tasks[0].profile, generate_config=not self._parallel
            )
        else:
            tasks.config = ""

    def update_samples(self) -> None:
        samples_view = self.query_one(SamplesView)
        active_and_started_samples = [
            sample for sample in active_samples() if sample.started is not None
        ]
        samples_view.set_samples(active_and_started_samples)

    def update_footer(self) -> None:
        left, right = task_footer(self._counters)
        footer = self.query_one(AppFooter)
        footer.left = left
        footer.right = right

    # track and display console unread state
    def handle_console_unread(self) -> None:
        # unread management
        tabs = self.query_one(TabbedContent)
        console_tab = tabs.get_tab("console")
        console_view = self.query_one(ConsoleView)

        def set_unread(unread: int | None) -> None:
            if unread is not None:
                console_tab.label = f"Console ({unread})"  # type: ignore[assignment]
            else:
                console_tab.label = "Console"  # type: ignore[assignment]

        self.watch(console_view, "unread", set_unread)

    # handle tab activations
    def handle_tab_activations(self) -> None:
        tabs = self.query_one(TabbedContent)
        console_view = self.query_one(ConsoleView)
        samples_view = self.query_one(SamplesView)

        async def set_active_tab(active: str) -> None:
            await console_view.notify_active(active == "console")
            await samples_view.notify_active(active == "samples")

        self.watch(tabs, "active", set_active_tab)

    # activate the tasks tab
    def activate_tasks_tab(self) -> None:
        tasks = self.query_one(TasksView)
        tasks.tasks.focus()  # force the tab to switch by focusing a child
        self.query_one(ContentTabs).focus()  # focus the tab control

    # capture output and route to console view and our buffer
    def on_print(self, event: Print) -> None:
        # remove trailing newline
        text = event.text
        if text.endswith("\n"):
            text = text[:-1]

        # track output and warnings (for printing at the end)
        if "WARNING" in text:
            self._warnings.append(text)
        else:
            self._output.append(text)

        # write to console view
        self.query_one(ConsoleView).write_ansi(text)

    # map ctrl+c to cancelling the worker
    @override
    async def action_quit(self) -> None:
        if self._worker and self._worker.is_running and not self._worker.is_cancelled:
            self._worker.cancel()
            self.update_title()

    # dynamic input panels
    async def add_input_panel(self, panel: InputPanel) -> None:
        tabs = self.query_one(TabbedContent)
        await tabs.add_pane(
            TabPane(panel.title, panel, id=as_input_panel_id(type(panel)))
        )

    def get_input_panel(self, panel_type: type) -> InputPanel | None:
        try:
            tab_pane = self.query_one(f"#{as_input_panel_id(panel_type)}")
            if len(tab_pane.children) > 0:
                return cast(InputPanel, tab_pane.children[0])
            else:
                return None
        except NoMatches:
            return None

    def display_counter(self, caption: str, value: str) -> None:
        self._counters[caption] = value
        self.update_footer()

    class InputPanelHost(InputPanel.Host):
        def __init__(self, app: "TaskScreenApp[TR]", tab_id: str) -> None:
            self.app = app
            self.tab_id = tab_id

        def set_title(self, title: str) -> None:
            tabs = self.app.query_one(TabbedContent)
            tab = tabs.get_tab(self.tab_id)
            tab.label = title  # type: ignore[assignment]

        def activate(self) -> None:
            # show the tab
            tabs = self.app.query_one(TabbedContent)
            tabs.show_tab(self.tab_id)

            # focus the first focuable child (this seems to be necessary
            # to get textual to reliably make the switch). after that, focus
            # the tabs control so the user can switch back w/ the keyboard
            tab_pane = self.app.query_one(f"#{self.tab_id}")
            panel = cast(InputPanel, tab_pane.children[0])
            for child in panel.walk_children(Widget):
                if child.focusable:
                    child.focus()
                    self.app.query_one(ContentTabs).focus()
                    break

        def deactivate(self) -> None:
            tabs = self.app.query_one(TabbedContent)
            if tabs.active == self.tab_id:
                self.app.activate_tasks_tab()

        def close(self) -> None:
            tabs = self.app.query_one(TabbedContent)
            tabs.remove_pane(self.tab_id)
            self.app.activate_tasks_tab()


class TextualTaskScreen(TaskScreen, Generic[TR]):
    def __init__(self, app: TaskScreenApp[TR]) -> None:
        self.app = app
        self.lock = anyio.Lock()

    def __exit__(self, *excinfo: Any) -> None:
        pass

    @override
    @contextlib.contextmanager
    def input_screen(
        self,
        header: str | None = None,
        transient: bool | None = None,
        width: int | None = None,
        record_event: bool = True,
    ) -> Iterator[Console]:
        with self.app.suspend_app():
            # get rich console
            console = rich.get_console()
            with input_screen_capture_suspended(console):
                # set width
                old_width: int | None = None
                if width:
                    old_width = console.width
                    console.width = min(old_width, width)

                try:
                    # record console activity for event
                    with input_screen_recording(console, record_event):
                        # print header if requested
                        if header:
                            style = f"{rich_theme().meta} bold"
                            console.rule(f"[{style}]{header}[/{style}]", style="black")
                            console.print("")

                        # yield the console
                        with record_console_input():
                            yield console

                finally:
                    # print one blank line
                    console.print("")

                    # reset width
                    if old_width:
                        console.width = old_width

    @override
    async def input_panel(self, panel_type: type[TP]) -> TP:
        async with self.lock:
            panel_widget = self.app.get_input_panel(panel_type)
            if panel_widget is None:
                panel_widget = panel_type(
                    TaskScreenApp[TR].InputPanelHost(
                        self.app, as_input_panel_id(panel_type)
                    ),
                )
                await self.app.add_input_panel(panel_widget)
            return cast(TP, panel_widget)


def as_input_panel_id(panel_type: type) -> str:
    return as_html_id("id-input-panel", panel_type.__name__)
