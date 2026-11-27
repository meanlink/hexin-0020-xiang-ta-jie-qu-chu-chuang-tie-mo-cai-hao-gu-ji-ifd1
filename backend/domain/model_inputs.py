from typing import Annotated, Optional

from pydantic import Field, model_validator

from domain.vocabulary import Code, Input, Label


class TrialSample(Input):
    feed_mm: Annotated[int, Field(ge=1, le=200000)]
    usable_width_mm: Annotated[int, Field(ge=180, le=3500)]
    cross_web_mm: Annotated[int, Field(ge=1, le=3500)]
    bevel_mm: Annotated[int, Field(ge=0, le=800)]
    thickness_um: Annotated[int, Field(ge=30, le=300)]
    panels: Annotated[int, Field(ge=1, le=2)]
    loss_mm: Annotated[int, Field(ge=0, le=200000)]

    @model_validator(mode="after")
    def panel_fits_web(self):
        if self.cross_web_mm > self.usable_width_mm:
            raise ValueError("cross-web panel width cannot exceed usable roll width")
        return self


class NewTrialBatch(Input):
    note: Optional[Label] = None
    samples: Annotated[list[TrialSample], Field(min_length=2, max_length=200)]

    @model_validator(mode="after")
    def covers_both_panel_kinds(self):
        kinds = {sample.panels for sample in self.samples}
        if kinds != {1, 2}:
            raise ValueError("trial batch must contain both single-panel and seamed samples")
        return self


class NewModelCandidate(Input):
    code: Code


class NewModelReview(Input):
    candidate_version: Code
    trial_batch_id: Annotated[int, Field(ge=1)]


class PublishModel(Input):
    candidate_version: Code
