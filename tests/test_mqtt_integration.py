from __future__ import annotations

import json
import os
import pathlib
import socket
import sys
import threading
import time
import unittest
import uuid

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[1]
APP_PATH = PROJECT_ROOT / "lifepo4wered_pi" / "app"
sys.path.insert(0, str(APP_PATH))

import lifepo4wered_lifecycle

try:
    import paho.mqtt.client as mqtt
except ImportError:
    mqtt = None


MQTT_HOST = os.getenv("MQTT_TEST_HOST", "")


@unittest.skipUnless(mqtt is not None and MQTT_HOST, "real Mosquitto/Paho test requires MQTT_TEST_HOST")
class RealMqttLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.identifier = f"integration_{uuid.uuid4().hex}"
        self.messages: list[tuple[str, str, bool]] = []
        self.message_event = threading.Event()
        self.connected_event = threading.Event()
        self.monitor = mqtt.Client(client_id=f"monitor-{uuid.uuid4().hex}", protocol=mqtt.MQTTv311)

        def on_connect(client, _userdata, _flags, result_code):
            if result_code == 0:
                client.subscribe([("lifepo4wered/#", 1), ("homeassistant/#", 1)])
                self.connected_event.set()

        def on_message(_client, _userdata, message):
            self.messages.append((message.topic, message.payload.decode("utf-8"), bool(message.retain)))
            self.message_event.set()

        self.monitor.on_connect = on_connect
        self.monitor.on_message = on_message
        deadline = time.monotonic() + 5
        while True:
            try:
                self.monitor.connect(MQTT_HOST, 1883, keepalive=10)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.1)
        self.monitor.loop_start()
        self.assertTrue(self.connected_event.wait(timeout=3), "monitor did not connect to Mosquitto")

    def tearDown(self) -> None:
        self.monitor.disconnect()
        self.monitor.loop_stop()

    def wait_for(self, predicate, timeout: float = 5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for message in list(self.messages):
                if predicate(message):
                    return message
            self.message_event.clear()
            self.message_event.wait(timeout=min(0.1, max(0.0, deadline - time.monotonic())))
        self.fail(f"MQTT condition not observed; messages={self.messages!r}")

    def new_session(self, controller):
        client = mqtt.Client(client_id=f"lifecycle-{uuid.uuid4().hex}", protocol=mqtt.MQTTv311)
        shutdown_command_topic = lifepo4wered_lifecycle.build_shutdown_command_topic(
            "lifepo4wered", self.identifier
        )
        session = lifepo4wered_lifecycle.LifecycleMqttSession(
            client=client,
            controller=controller,
            shutdown_command_topic=shutdown_command_topic,
            discovery_prefix="homeassistant",
            topic_prefix="lifepo4wered",
            device_name="Integration Pi",
            device_identifier=self.identifier,
        )
        return session, shutdown_command_topic

    def test_discovery_subscription_reconnect_and_clean_offline(self) -> None:
        class Controller:
            def __init__(self):
                self.commands = []

            def handle_mqtt_command(self, topic, payload, retained):
                self.commands.append((topic, payload, retained))
                return True

        controller = Controller()
        session, shutdown_command_topic = self.new_session(controller)
        availability = f"lifepo4wered/{self.identifier}/lifecycle/availability"
        session.start(MQTT_HOST, 1883)
        self.wait_for(lambda item: item[:2] == (availability, "online"))

        sequence = [
            (topic, payload)
            for topic, payload, _retained in self.messages
            if (topic == availability and payload in {"offline", "online"}) or topic.endswith("/config")
        ]
        self.assertEqual(sequence[0], (availability, "offline"))
        self.assertEqual(
            sequence[1][0],
            f"homeassistant/button/{self.identifier}_safe_host_shutdown/config",
        )
        self.assertEqual(
            sequence[2],
            (f"homeassistant/button/{self.identifier}_safe_host_reboot/config", ""),
        )
        self.assertEqual(sequence[3], (availability, "online"))
        self.assertEqual(json.loads(sequence[1][1])["availability_topic"], availability)

        session.client.publish(shutdown_command_topic, "PRESS", qos=1)
        deadline = time.monotonic() + 3
        while not controller.commands and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(controller.commands, [(shutdown_command_topic, b"PRESS", False)])

        online_count = sum(item[:2] == (availability, "online") for item in self.messages)
        # Simulate EOF and let Paho's network thread close its own descriptor.
        session.client.socket().shutdown(socket.SHUT_RDWR)
        self.wait_for(
            lambda _item: sum(item[:2] == (availability, "online") for item in self.messages) > online_count
        )

        offline_count = sum(item[:2] == (availability, "offline") for item in self.messages)
        self.assertTrue(session.close())
        self.wait_for(
            lambda _item: sum(item[:2] == (availability, "offline") for item in self.messages) > offline_count
        )

        verifier_messages = []
        verifier = mqtt.Client(client_id=f"verifier-{uuid.uuid4().hex}", protocol=mqtt.MQTTv311)
        verifier.on_message = lambda _client, _userdata, message: verifier_messages.append(message)
        verifier.connect(MQTT_HOST, 1883, keepalive=10)
        verifier.subscribe(
            [
                (availability, 1),
                (f"homeassistant/button/{self.identifier}_safe_host_shutdown/config", 1),
            ]
        )
        verifier.loop_start()
        deadline = time.monotonic() + 3
        while len(verifier_messages) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        verifier.disconnect()
        verifier.loop_stop()
        retained = {message.topic: message for message in verifier_messages}
        self.assertEqual(retained[availability].payload, b"offline")
        self.assertTrue(all(message.retain for message in retained.values()))
        for topic, message in retained.items():
            if topic.endswith("/config"):
                self.assertEqual(json.loads(message.payload)["availability_topic"], availability)

    def test_unclean_socket_loss_publishes_offline_lwt(self) -> None:
        class Controller:
            def handle_mqtt_command(self, _topic, _payload, _retained):
                return False

        session, _shutdown_command_topic = self.new_session(Controller())
        availability = f"lifepo4wered/{self.identifier}/lifecycle/availability"
        session.start(MQTT_HOST, 1883)
        self.wait_for(lambda item: item[:2] == (availability, "online"))
        self.messages.clear()

        session.begin_closing()
        # Simulate EOF and let Paho's network thread close its own descriptor.
        session.client.socket().shutdown(socket.SHUT_RDWR)
        session.client.loop_stop()
        self.wait_for(lambda item: item[:2] == (availability, "offline"))


if __name__ == "__main__":
    unittest.main()
