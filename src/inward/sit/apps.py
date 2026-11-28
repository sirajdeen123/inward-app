from django.apps import AppConfig


class SitConfig(AppConfig):
    name = "inward.sit"
    label = "sit"
    verbose_name = "SIT import and monitoring"

    def ready(self):
        from inward.accounts import approvals
        from inward.sit import leftout, paper
        approvals.register(leftout.BRING_BACK, leftout.apply_bring_back)
        approvals.register(paper.PERM, paper.apply)
        approvals.register(leftout.PRE_GO_LIVE, leftout.apply_pre_go_live)
