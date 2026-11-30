import unittest
from pathlib import Path

from render_cronjob import build_cronjob


class RenderCronJobTests(unittest.TestCase):
    def test_cronjob_embeds_current_poller_and_uses_existing_service_account(self):
        resource = build_cronjob()
        pod_spec = resource["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        container = pod_spec["containers"][0]
        poller_source = (
            Path(__file__).with_name("poller.py").read_text(encoding="utf-8")
        )

        self.assertEqual(resource["kind"], "CronJob")
        self.assertEqual(pod_spec["serviceAccountName"], "konflux-bot-2")
        self.assertEqual(container["command"], ["python3", "-c"])
        self.assertEqual(container["args"], [poller_source])
        self.assertEqual(
            next(
                env["value"]
                for env in container["env"]
                if env["name"] == "POLL_DRY_RUN"
            ),
            "true",
        )
        self.assertNotIn("volumes", pod_spec)

    def test_live_render_is_explicit(self):
        resource = build_cronjob(dry_run=False)
        container = resource["spec"]["jobTemplate"]["spec"]["template"]["spec"][
            "containers"
        ][0]

        self.assertEqual(
            next(
                env["value"]
                for env in container["env"]
                if env["name"] == "POLL_DRY_RUN"
            ),
            "false",
        )


if __name__ == "__main__":
    unittest.main()
