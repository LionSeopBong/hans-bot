import pipeline


def _cfg(**extra):
    return {"taskBudgetUsd": 2, **extra}


def test_read_only_dirs_added_and_write_denied():
    args = pipeline.implement_args(_cfg(readOnlyDirs=["D:\\STUDIOLAB\\작업 문서"]), {})
    i = args.index("--add-dir")
    assert args[i + 1] == "D:\\STUDIOLAB\\작업 문서"
    denied = args[args.index("--disallowedTools") + 1].split(",")
    assert "Edit(//d/STUDIOLAB/작업 문서/**)" in denied
    assert "Write(//d/STUDIOLAB/작업 문서/**)" in denied


def test_no_read_only_dirs():
    args = pipeline.implement_args(_cfg(), {})
    assert "--add-dir" not in args
    assert "--disallowedTools" not in args
