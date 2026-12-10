"""Twelve Commander tools. The worker owns simulation execution."""

from functools import lru_cache
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from ..ops.control import CandidateStatusChange, ControlService, PlanPatch, SeedInput, StatusChange


def create_server(root_dir=Path("."), *, service=None):
    server = FastMCP("wq-autoforge-commander")

    @lru_cache(maxsize=1)
    def control():
        return service or ControlService(root_dir)

    @server.tool()
    def autoforge_overview() -> dict:
        """Read local worker, quota, seed, candidate and plan status."""
        return control().overview()

    @server.tool()
    def autoforge_daily_brief(refresh_genius: bool = False) -> dict:
        """Collect allowlisted BRAIN evidence and the latest 24 hours of worker activity."""
        return control().daily_brief(refresh_genius)

    @server.tool()
    def autoforge_genius_rank(what_if: str = "", refresh: bool = False, season: str = "") -> dict:
        """Estimate six-dimensional Genius standings; use the local board unless explicitly refreshed."""
        return control().genius_rank(what_if=what_if, refresh=refresh, season=season)

    @server.tool()
    def autoforge_list_themes() -> list[dict]:
        """List active BRAIN themes and recommended dataset identifiers."""
        return control().list_themes()

    @server.tool()
    def autoforge_dataset_brief(region: str, universe: str, delay: int, dataset_id: str,
                                theme_only: bool = True) -> dict:
        """Read live fields and offline morphology evidence for one dataset."""
        return control().dataset_brief(region, universe, delay, dataset_id, theme_only)

    @server.tool()
    def autoforge_list_seeds(status: str = "", track: str = "") -> list[dict]:
        """List local research seeds ordered by priority and age."""
        return control().store.list_idea_seeds(status or None, track or None)

    @server.tool()
    def autoforge_add_seed(track: str, region: str, universe: str, delay: int, dataset_id: str, hypothesis: str,
                           prototype_expressions: list[str], priority: int = 80, theme_id: str = "",
                           pyramid_key: str = "", stop_criteria: dict | None = None, notes: str = "") -> dict:
        """Queue a research hypothesis for independent worker execution."""
        return control().add_seed(SeedInput(track=track, region=region, universe=universe, delay=delay,
            dataset_id=dataset_id, hypothesis=hypothesis, prototype_expressions=prototype_expressions,
            priority=priority, theme_id=theme_id, pyramid_key=pyramid_key, stop_criteria=stop_criteria or {},
            notes=notes), source="gemini")

    @server.tool()
    def autoforge_update_plan(daily_sim_limit: int | None = None, track_weights: dict | None = None,
                              active_focus: list[str] | None = None, notes: str | None = None) -> dict:
        """Validate, version and atomically replace the local worker plan."""
        return control().update_plan(PlanPatch(daily_sim_limit=daily_sim_limit, track_weights=track_weights,
            active_focus=active_focus, notes=notes), source="gemini")

    @server.tool()
    def autoforge_list_candidates(track: str = "", status: str = "READY") -> list[dict]:
        """List candidate evidence for manual review."""
        return control().store.list_candidates(track or None, status or None)

    @server.tool()
    def autoforge_mark_candidate(alpha_id: str, status: str) -> dict:
        """Update a local candidate status. SUBMITTED records an already completed human action."""
        change = CandidateStatusChange(status=status)
        return control().mark_candidate(alpha_id, change.status)

    @server.tool()
    def autoforge_save_daily_report(report_date: str, markdown_body: str, summary: dict,
                                     send_feishu: bool = True) -> dict:
        """Save the China-date diagnosis and optionally send its Feishu summary."""
        return control().save_report(report_date, markdown_body, summary, send_feishu)

    @server.tool()
    def autoforge_control_worker(status: str, confirm_captcha_resolved: bool = False) -> dict:
        """Set local worker state; clearing CAPTCHA requires an explicit human confirmation."""
        return control().control_worker(StatusChange(status=status, confirm_captcha_resolved=confirm_captcha_resolved))

    return server


def main():
    create_server().run(transport="stdio")


if __name__ == "__main__":
    main()
