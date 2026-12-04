from datetime import UTC, datetime

from embeint_htf_station.config import StageSettings
from embeint_htf_station.stages.base import StageContext, StageLogger, StageResult


class OperatorPromptStage:
    def __init__(self, settings: StageSettings) -> None:
        self.settings = settings

    async def run(self, logger: StageLogger, context: StageContext) -> StageResult:
        started_at = datetime.now(UTC)
        if self.settings.prompt is None:
            raise ValueError("operator_prompt requires a prompt definition")
        decision = await context.operator.request(prompt_key=self.settings.prompt.key)
        context.operator_decisions[self.settings.prompt.key] = decision
        context.set_output(self.settings.name, "operator.choice", decision.choice_id, verified=decision.outcome == "passed")
        return StageResult(self.settings.name, decision.outcome, started_at, datetime.now(UTC))
