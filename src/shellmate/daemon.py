"""Composition root: wire everything, run until signalled, adopt on start."""

from __future__ import annotations

import asyncio
import logging
import signal

from shellmate.adapters.agents.claude_code import ClaudeCodeAdapter
from shellmate.adapters.agents.mock import MockAgentAdapter
from shellmate.adapters.channels.console import ConsoleChannel
from shellmate.adapters.channels.telegram import TelegramChannel
from shellmate.adapters.store.sqlite import SqliteStore
from shellmate.adapters.vcs.github import GitHubProvider
from shellmate.core.events import EventKind, PlatformEvent
from shellmate.core.models import OperatingMode
from shellmate.services import pidfile
from shellmate.services.approval import ApprovalService
from shellmate.services.bus import EventBus
from shellmate.services.checkpoint import Checkpointer
from shellmate.services.ci_watch import CiWatcher
from shellmate.services.commands import CommandHandler
from shellmate.services.config import Config, load_config
from shellmate.services.identity import policy_from_config
from shellmate.services.logsetup import setup_logging
from shellmate.services.notify import Notifier
from shellmate.services.orchestrator import SprintOrchestrator
from shellmate.services.publish import Publisher
from shellmate.services.quota import QuotaTracker
from shellmate.services.registry import AgentRegistry
from shellmate.services.scheduler import Scheduler
from shellmate.services.scrum_registry import make_scrum_provider
from shellmate.services.supervisor import Deps, SupervisorConfig
from shellmate.services.task_coordinator import TaskCoordinator
from shellmate.services.task_workspace import TaskWorkspace
from shellmate.services.workspace import WorkspaceManager

log = logging.getLogger(__name__)


class Daemon:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.store = SqliteStore(cfg.db_path)
        self.bus = EventBus(self.store)
        self.workspace = WorkspaceManager(cfg.worktrees_dir)
        self.notifier = Notifier(self.bus)
        self.registry = AgentRegistry()
        self.registry.register(MockAgentAdapter())
        self.registry.register(ClaudeCodeAdapter())
        self.registry.load_entry_points()
        sup_cfg = SupervisorConfig(
            poll_interval_s=cfg.poll_interval_s,
            event_wait_timeout_s=cfg.event_wait_timeout_s,
            periodic_checkpoint_s=cfg.periodic_checkpoint_s,
            gate_timeout_s=cfg.gate_timeout_s,
            permission_mode=cfg.permission_mode)
        provider = GitHubProvider() if cfg.publish_provider == "github" else None
        self.publisher = Publisher(self.store, self.bus, provider)
        self.deps = Deps(
            store=self.store, bus=self.bus, workspace=self.workspace,
            checkpointer=Checkpointer(self.store, self.workspace, self.bus),
            quota=QuotaTracker(self.store, self.bus, jitter_range_s=cfg.resume_jitter_s),
            notifier=self.notifier, registry=self.registry,
            transcripts_dir=cfg.transcripts_dir, cfg=sup_cfg,
            approvals=ApprovalService(self.store, self.bus, self.notifier),
            publisher=self.publisher)
        self.scheduler = Scheduler(self.deps, max_concurrent=cfg.max_concurrent,
                                   tick_s=cfg.tick_s, budget=cfg.budget)
        self.commands = CommandHandler(
            self.store, self.bus,
            identity=policy_from_config(cfg.identity.model_dump()),
            templates=cfg.templates)
        self.channels: list = [ConsoleChannel()]
        if cfg.telegram.enabled():
            self.channels.append(TelegramChannel(cfg.telegram.token,
                                                 cfg.telegram.allowed_chat_ids))
        # Sprint orchestration sits *above* the scheduler: it decides which external
        # Tasks deserve a Run, then hands them over. With no provider configured this
        # is None and ShellMate behaves exactly as v0.1.
        self.orchestrators: list[SprintOrchestrator] = []
        # Closes the loop for standalone runs: red CI becomes a follow-up task.
        # Scrum tasks are excluded — their coordinator already owns the PR loop.
        self.ci_watcher = CiWatcher(self.store, self.bus, provider, self.notifier)
        self._ci_task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self.started = asyncio.Event()  # readiness: store migrated, scheduler running
        self._api_server = None
        self._api_task: asyncio.Task | None = None

    async def run(self) -> None:
        await self.store.connect()
        await self.store.migrate()
        # Record where we are, so `shellmate stop` never has to ask permission from
        # the thing it is trying to stop.
        pidfile.write(str(self.cfg.data_path))
        await self.bus.publish(PlatformEvent(kind=EventKind.DAEMON, data={"event": "started"}))
        for channel in self.channels:
            await channel.start(self.commands.handle)
            self.notifier.add_channel(channel)
        log.info("daemon up: agents=%s channels=%s max_concurrent=%d",
                 self.registry.names(), [c.name for c in self.channels],
                 self.cfg.max_concurrent)
        log.info("budget: %s", self.cfg.budget.describe())
        if self.cfg.budget.task_budget().is_unlimited():
            # Not an error — running uncapped is allowed. But it should never be
            # something you discover from the invoice, so say it out loud once, at
            # the moment the thing that would spend the money starts.
            log.warning(
                "no budget ceiling is set: a task will run until it finishes or the "
                "provider's quota stops it. Set [budget] max_tokens in your config "
                "to bound it.")
        await self.scheduler.start()
        await self._start_orchestrators()
        self._ci_task = asyncio.create_task(self._ci_loop(), name="ci-watch")
        await self._start_api()
        self._install_signal_handlers()
        self.started.set()
        await self._stop.wait()
        log.info("shutting down: checkpointing in-flight runs")
        await self._stop_api()
        if self._ci_task is not None:
            self._ci_task.cancel()
            try:
                await self._ci_task
            except asyncio.CancelledError:
                pass
        for orch in self.orchestrators:
            await orch.stop()
        await self.scheduler.stop()
        for channel in self.channels:
            try:
                await channel.stop()
            except Exception:  # noqa: BLE001
                log.exception("channel %s failed to stop", channel.name)
        await self.bus.publish(PlatformEvent(kind=EventKind.DAEMON, data={"event": "stopped"}))
        await self.store.close()
        pidfile.clear(str(self.cfg.data_path))

    async def _ci_loop(self) -> None:
        """Poll published runs. Survives anything: a code host being down for an
        hour must not take the daemon with it."""
        while not self._stop.is_set():
            try:
                await self.ci_watcher.tick()
            except Exception:  # noqa: BLE001
                log.exception("ci watch tick failed")
            await asyncio.sleep(self.cfg.ci_poll_s)

    async def _start_orchestrators(self) -> None:
        """One orchestrator per registered project.

        Per project rather than one global loop because a sprint belongs to a
        repository: its provider, its branch naming, its merge policy and its
        concurrency budget are all project-scoped, and a shared loop would have to
        re-derive all of that on every task anyway.
        """
        if not self.cfg.scrum.enabled():
            return
        provider = make_scrum_provider(self.cfg.scrum.provider)
        if provider is None:
            log.error("unknown scrum provider %r; sprint orchestration disabled",
                      self.cfg.scrum.provider)
            return
        usable, why = await provider.available()
        if not usable:
            log.error("scrum provider %s unusable: %s", provider.name, why)
            return

        workspaces = TaskWorkspace(self.store, self.workspace)
        for project in await self.store.list_projects():
            coordinator = TaskCoordinator(self.store, self.bus,
                                          vcs=self.publisher.provider)
            orch = SprintOrchestrator(
                self.store, self.bus, provider, workspaces,
                notifier=self.notifier, coordinator=coordinator,
                publisher=self.publisher,
                report_status=self.cfg.scrum.report_status,
                artifacts_dir=str(self.cfg.data_path),
                budget=self.cfg.budget,
                max_concurrent_tasks=self.cfg.scrum.max_concurrent_tasks,
                mode=OperatingMode(self.cfg.scrum.mode))
            await orch.start(project, tick_s=self.cfg.scrum.tick_s)
            self.orchestrators.append(orch)
        if self.orchestrators:
            log.info("sprint orchestration on: provider=%s mode=%s projects=%d",
                     provider.name, self.cfg.scrum.mode, len(self.orchestrators))

    async def _start_api(self) -> None:
        """Serve REST/WS in-process, so the API sees the same store and event bus."""
        if not self.cfg.api.enabled:
            return
        problem = self.cfg.api.validate_exposure()
        if problem:
            log.error("API not started: %s", problem)
            return
        import uvicorn

        from shellmate.api.app import create_app

        app = create_app(self.store, self.bus, token=self.cfg.api.token,
                         worktrees_dir=self.cfg.worktrees_dir)
        config = uvicorn.Config(app, host=self.cfg.api.host, port=self.cfg.api.port,
                                log_level=self.cfg.log_level.lower(), access_log=False)
        self._api_server = uvicorn.Server(config)
        self._api_server.install_signal_handlers = lambda: None  # the daemon owns signals
        self._api_task = asyncio.create_task(self._api_server.serve(), name="api")
        log.info("API listening on http://%s:%d%s (token %s)",
                 self.cfg.api.host, self.cfg.api.port, "/v1",
                 "required" if self.cfg.api.token else "not set — loopback only")

    async def _stop_api(self) -> None:
        if self._api_server is not None:
            self._api_server.should_exit = True
        if self._api_task is not None:
            try:
                await asyncio.wait_for(self._api_task, timeout=10)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._api_task.cancel()

    def request_stop(self) -> None:
        self._stop.set()

    def _install_signal_handlers(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, self.request_stop)
            except (NotImplementedError, RuntimeError):  # pragma: no cover
                pass


def main(config_path: str | None = None) -> None:
    cfg = load_config(config_path)
    cfg.data_path.mkdir(parents=True, exist_ok=True)
    setup_logging(cfg.log_level, cfg.log_file)
    asyncio.run(Daemon(cfg).run())


if __name__ == "__main__":
    main()
