from django.apps import AppConfig


class IwConfig(AppConfig):
    name = "inward.iw"
    label = "iw"
    verbose_name = "IW vehicles and consignments"

    def ready(self):
        from inward.accounts import approvals
        from inward.iw import closure, services, unloading

        approvals.register("IW_VOID", services.apply_void)
        approvals.register("IW_CORRECT", services.apply_correction)
        approvals.register("UNLOADING_EXEMPT", unloading.apply_exempt)
        approvals.register("IW_REOPEN", closure.apply_reopen)
        from inward.iw import lateship
        approvals.register(lateship.PERM, lateship.apply)
        from inward.iw import ewb
        approvals.register("EWB_MRA_RELEASE", ewb.apply_release)
        from inward.iw import recon
        approvals.register(recon.ACCEPT, recon.apply_accept)
        from inward.iw import masterfiles
        masterfiles.setup()
