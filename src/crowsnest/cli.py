"""crowsnest CLI: a thin layer over config -> scanner -> sink."""

from __future__ import annotations

import logging
import warnings
from pathlib import Path
from typing import Annotated

import typer
from pydantic import ValidationError
from rich.console import Console
from rich.logging import RichHandler
from rich.table import Table

from crowsnest import __version__
from crowsnest.config import ScanConfig, load_config
from crowsnest.kube import Discovery, KubeClient, classify_cluster_error
from crowsnest.model import ClusterTarget, ScanReport
from crowsnest.progress import STYLE, ScanProgress
from crowsnest.scanner import run_scan
from crowsnest.selector import Selector
from crowsnest.sinks import NullSink
from crowsnest.sinks.sqlite import SQLiteSink

app = typer.Typer(
    help="Kubernetes inventory scanner: what runs where, and in what state.",
    no_args_is_help=True,
    pretty_exceptions_show_locals=False,
)
console = Console(stderr=True)

EXIT_OK, EXIT_CLUSTER_FAILED, EXIT_CONFIG = 0, 1, 2

_STYLE = STYLE

SelectorOpt = Annotated[
    list[str] | None,
    typer.Option(
        "--selector",
        "-l",
        help="Only clusters whose config labels match, e.g. 'region=EMEA', "
        "'environment in (prod,staging)'. Repeatable; all must match.",
    ),
]

ConfigArg = Annotated[
    Path,
    typer.Argument(exists=True, dir_okay=False, readable=True, help="Scan config (YAML)."),
]


@app.callback()
def main(
    verbose: Annotated[
        int, typer.Option("--verbose", "-v", count=True, help="-v info, -vv debug")
    ] = 0,
    version: Annotated[bool, typer.Option("--version", help="Show version and exit.")] = False,
) -> None:
    if version:
        console.print(f"crowsnest {__version__}")
        raise typer.Exit()
    level = (logging.WARNING, logging.INFO, logging.DEBUG)[min(verbose, 2)]
    logging.basicConfig(
        level=level,
        format="%(message)s",
        handlers=[RichHandler(console=console, show_path=False)],
    )
    # `insecure-skip-tls-verify` is a deliberate kubeconfig choice; don't warn per request.
    warnings.filterwarnings("ignore", message="Unverified HTTPS request")
    if verbose < 2:  # the kubernetes client is chatty
        logging.getLogger("kubernetes").setLevel(logging.WARNING)
        logging.getLogger("urllib3").setLevel(logging.ERROR)


def _targets(
    config: ScanConfig, only: list[str] | None, selector: list[str] | None
) -> list[ClusterTarget]:
    try:
        return config.targets(only, Selector.parse(*(selector or [])))
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        if selector:
            values: dict[str, set[str]] = {}
            for t in config.targets():
                for k, v in t.labels.items():
                    values.setdefault(k, set()).add(v)
            console.print("Labels in this config:")
            for k in sorted(values):
                console.print(f"  {k}: {', '.join(sorted(values[k]))}")
        raise typer.Exit(EXIT_CONFIG) from None


def _load(path: Path) -> ScanConfig:
    try:
        return load_config(path)
    except ValidationError as exc:
        console.print(f"[red]Invalid config {path}[/red]")
        for err in exc.errors():
            loc = ".".join(str(p) for p in err["loc"]) or "(root)"
            console.print(f"  [bold]{loc}[/bold]: {err['msg']}")
        raise typer.Exit(EXIT_CONFIG) from None
    except (OSError, ValueError) as exc:
        console.print(f"[red]Cannot load {path}:[/red] {exc}")
        raise typer.Exit(EXIT_CONFIG) from None


@app.command()
def scan(
    config_path: ConfigArg,
    db: Annotated[Path, typer.Option("--db", help="SQLite database to write.")] = Path(
        "crowsnest.db"
    ),
    parallel: Annotated[
        int | None,
        typer.Option(
            "--parallel", "-p", min=1, help="Clusters at once [default: defaults.parallel, 8]."
        ),
    ] = None,
    only: Annotated[
        list[str] | None, typer.Option("--only", help="Scan only this cluster (repeatable).")
    ] = None,
    selector: SelectorOpt = None,
    report: Annotated[
        Path | None, typer.Option("--report", help="Also write a JSON scan report here.")
    ] = None,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Collect, but do not write the database.")
    ] = False,
) -> None:
    """Scan all clusters in the config once, in parallel, and write the results to SQLite."""
    config = _load(config_path)
    targets = _targets(config, only, selector)
    specs = config.resource_specs()
    parallel = parallel or config.defaults.parallel

    console.print(
        f"Scanning [bold]{len(targets)}[/bold] cluster(s) for [bold]{len(specs)}[/bold] "
        f"resource types, {min(parallel, len(targets))} at a time"
    )

    sink = NullSink() if dry_run else SQLiteSink(db)
    try:
        with ScanProgress(console, len(targets), len(specs)) as progress:
            result = run_scan(targets, specs, sink, parallel=parallel, observer=progress)
    finally:
        if isinstance(sink, SQLiteSink):
            sink.close()

    console.print()
    console.print(_summary(result))
    if report:
        report.write_text(result.model_dump_json(indent=2))
    if not dry_run:
        console.print(f"Wrote [bold]{db}[/bold]. Browse it with: [cyan]datasette {db}[/cyan]")
    raise typer.Exit(EXIT_OK if result.ok else EXIT_CLUSTER_FAILED)


def _summary(report: ScanReport) -> Table:
    table = Table(title="Scan summary", title_justify="left")
    for col, kw in (
        ("cluster", {}),
        ("status", {}),
        ("version", {}),
        ("objects", {"justify": "right"}),
        ("time", {"justify": "right"}),
        ("problems", {"overflow": "fold", "max_width": 70}),
    ):
        table.add_column(col, **kw)
    for r in sorted(report.clusters, key=lambda r: (r.status.healthy, r.name)):
        style = _STYLE.get(r.status, "red")
        failed = [f"{s.kind}: {s.status.value}" for s in r.resources if s.status.failed]
        table.add_row(
            r.name,
            f"[{style}]{r.status.value}[/{style}]",
            r.server_version or "-",
            str(r.object_count),
            f"{r.duration_s:.1f}s",
            r.error if r.status not in _STYLE else ", ".join(failed),
        )
    return table


@app.command()
def validate(config_path: ConfigArg, selector: SelectorOpt = None) -> None:
    """Check the config and show what a scan would do (with -l: which clusters match)."""
    config = _load(config_path)
    targets = _targets(config, None, selector)
    clusters = Table(title="Clusters", title_justify="left")
    for col in ("name", "source", "context", "labels", "timeout"):
        clusters.add_column(col)
    for t in targets:
        source = "in-cluster" if t.in_cluster else str(t.kubeconfig or "~/.kube/config")
        missing = t.kubeconfig is not None and not t.kubeconfig.exists()
        clusters.add_row(
            t.name,
            f"[red]{source} (missing)[/red]" if missing else source,
            t.context or "(current)",
            ", ".join(f"{k}={v}" for k, v in t.labels.items()),
            f"{t.timeout:g}s",
        )
    console.print(clusters)

    resources = Table(title="Resources", title_justify="left")
    for col in ("group", "kind", "version"):
        resources.add_column(col)
    for s in config.resource_specs():
        resources.add_row(s.group or "(core)", s.kind, s.version or "(preferred)")
    console.print(resources)


@app.command()
def discover(
    config_path: ConfigArg,
    cluster: Annotated[str, typer.Option("--cluster", "-c", help="Cluster name from the config.")],
    selected_only: Annotated[
        bool, typer.Option("--selected-only", help="Show only resources the config selects.")
    ] = False,
) -> None:
    """List the resource types a cluster serves, marking those the config selects."""
    config = _load(config_path)
    try:
        (target,) = config.targets([cluster])
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(EXIT_CONFIG) from None

    selected = {s.key for s in config.resource_specs()}
    try:
        with KubeClient(target) as client:
            resources = Discovery(client).all_listable()
    except Exception as exc:
        status, error = classify_cluster_error(exc)
        console.print(f"[red]{cluster}: {status.value}[/red] {error}")
        raise typer.Exit(EXIT_CLUSTER_FAILED) from None

    table = Table(title=f"API resources in {cluster}", title_justify="left")
    for col in ("", "group", "kind", "version", "scope"):
        table.add_column(col)
    found = set()
    for r in sorted(resources, key=lambda r: ((r.group, r.kind) not in selected, r.group, r.kind)):
        is_selected = (r.group, r.kind) in selected
        found.add((r.group, r.kind))
        if is_selected or not selected_only:
            table.add_row(
                "[green]✓[/green]" if is_selected else "",
                r.group or "(core)",
                r.kind,
                r.version,
                "namespaced" if r.namespaced else "cluster",
            )
    console.print(table)
    if missing := sorted(selected - found):
        console.print(
            "Selected but not served (recorded as not_installed): "
            + ", ".join(f"{k}.{g}" if g else k for g, k in missing)
        )


if __name__ == "__main__":
    app()
