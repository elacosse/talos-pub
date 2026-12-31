from collections.abc import Callable
from pathlib import Path

import pytest


@pytest.fixture
def operational_prompts() -> Callable[[Path, str], None]:
    def write(root: Path, channels_dir: str = "Agents/Channels") -> None:
        path = root / Path(channels_dir).parent / "Prompts" / "operational.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "step_limit: test step prompt\npdf_inspection: test pdf prompt\nheartbeat: test heartbeat prompt\n"
        )

    return write
