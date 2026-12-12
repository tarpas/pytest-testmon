import os
import sys
import re

try:
    from coverage.tracer import CTracer as Tracer  # pylint: disable=no-name-in-module
except ImportError:
    from coverage.pytracer import PyTracer as Tracer

from dataclasses import dataclass

from coverage import Coverage


def _is_dogfooding(coverage_stack):
    return coverage_stack


def _is_debugger():
    return sys.gettrace() and not isinstance(sys.gettrace(), Tracer)


def _inside_running_test():
    # True for a session which a test of this same process started. A
    # subprocess inherits PYTEST_CURRENT_TEST, so look at the call stack.
    frame = sys._getframe(1)  # pylint: disable=protected-access
    while frame is not None:
        code = frame.f_code
        if code.co_name == "runtestprotocol" and code.co_filename.endswith(
            os.path.join("_pytest", "runner.py")
        ):
            return True
        frame = frame.f_back
    return False


def _is_coverage():
    # An outer coverage.py measurement, e.g. `coverage run -m pytest`. Starting
    # testmon's own Coverage would pause it for the whole session. A session
    # which a running test started shares its lines with the outer one instead.
    if _inside_running_test():
        return False
    return Coverage.current() is not None


def _get_notestmon_reasons(options):
    if options["no-testmon"]:
        return "deactivated through --no-testmon"

    if not any(
        options.get(t, False)
        for t in [
            "testmon",
            "testmon_noselect",
            "testmon_nocollect",
            "testmon_forceselect",
            "tmnet",
        ]
    ):
        return "not mentioned"

    return None


def _get_nocollect_reasons(
    options,
    debugger=False,
    coverage=False,
    dogfooding=False,
    cov_plugin=False,
):
    if options["testmon_nocollect"]:
        return [None]

    if cov_plugin:
        return []

    if coverage and not dogfooding:
        return ["coverage.py was detected and simultaneous collection is not supported"]

    if debugger and not dogfooding:
        return ["it's not compatible with debugger"]

    return []


def _get_noselect_reasons(options):
    if options["testmon_forceselect"]:
        return []

    if options["testmon_noselect"]:
        return [None]

    if options["keyword"]:
        return ["-k was used"]

    if options["markexpr"]:
        return ["-m was used"]

    # `--lf` is registered by the cacheprovider plugin, absent with `-p no:cacheprovider`
    if options.get("lf"):
        return ["--lf was used"]

    file_or_dir = options.get("file_or_dir") or []
    if any(re.match(r"(.*)\.py::(.*)", opt) for opt in file_or_dir):
        return ["you selected tests manually"]

    return []


def _formulate_deactivation(what, reasons):
    if reasons:
        return [
            f"{what} automatically deactivated because {reasons[0]}, "
            if reasons[0]
            else what + " deactivated, "
        ]
    return []


@dataclass
class TmConf:
    message: str
    collect: bool
    select: bool
    tmnet: bool = False

    def __eq__(self, other):
        return (
            self.message == other.message
            and self.collect == other.collect
            and self.select == other.select
            and self.tmnet == other.tmnet
        )


def _header_collect_select(
    options,
    debugger=False,
    coverage=False,
    dogfooding=False,
    cov_plugin=False,
) -> TmConf:
    notestmon_reasons = _get_notestmon_reasons(options)

    if notestmon_reasons == "not mentioned":
        return TmConf(None, False, False)
    if notestmon_reasons:
        return TmConf("testmon: " + notestmon_reasons, False, False)

    nocollect_reasons = _get_nocollect_reasons(
        options,
        debugger=debugger,
        coverage=coverage,
        dogfooding=dogfooding,
        cov_plugin=cov_plugin,
    )

    noselect_reasons = _get_noselect_reasons(options)

    if nocollect_reasons or noselect_reasons:
        message = "".join(
            _formulate_deactivation("collection", nocollect_reasons)
            + _formulate_deactivation("selection", noselect_reasons)
        )
    else:
        message = ""

    return TmConf(
        f"testmon: {message}",
        not bool(nocollect_reasons),
        not bool(noselect_reasons),
        bool(options.get("tmnet")),
    )


def header_collect_select(config, coverage_stack, cov_plugin=None) -> TmConf:
    options = vars(config.option)
    return _header_collect_select(
        options,
        debugger=_is_debugger(),
        coverage=_is_coverage(),
        dogfooding=_is_dogfooding(coverage_stack),
        # pytest-cov is registered whenever it is installed; it only shares its
        # measurement with testmon when it was started with --cov.
        cov_plugin=cov_plugin if getattr(cov_plugin, "_started", False) else None,
    )
