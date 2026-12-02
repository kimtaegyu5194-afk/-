"""Optional Gazebo view of the existing fixture; owns only its own GUI process."""
from contextlib import contextmanager
import math
import os
from pathlib import Path
import signal
import subprocess
import time
import xml.etree.ElementTree as ET


def box_visual(link, name, size, color, pose="0 0 0 0 0 0"):
    visual = ET.SubElement(link, "visual", name=name)
    ET.SubElement(visual, "pose").text = pose
    geometry = ET.SubElement(visual, "geometry")
    ET.SubElement(ET.SubElement(geometry, "box"), "size").text = size
    material = ET.SubElement(visual, "material")
    for channel in ("ambient", "diffuse"):
        ET.SubElement(material, channel).text = color
    return visual


def decorate(world, scenario, output):
    """Visuals have no collision geometry and cannot change drop dynamics."""
    ET.SubElement(world, "plugin", filename="gz-sim-scene-broadcaster-system",
                  name="gz::sim::systems::SceneBroadcaster")
    scene = ET.SubElement(world, "scene")
    ET.SubElement(scene, "ambient").text = "0.6 0.6 0.6 1"
    ET.SubElement(scene, "background").text = "0.72 0.83 0.94 1"
    light = ET.SubElement(world, "light", name="sun", type="directional")
    ET.SubElement(light, "direction").text = "-0.3 0.2 -1"
    ET.SubElement(light, "diffuse").text = "0.9 0.9 0.9 1"
    ground = ET.SubElement(world, "model", name="view_ground")
    ET.SubElement(ground, "static").text = "true"
    z = scenario.raw.get("ground_height")
    z = scenario.target.center.z if z is None else z
    ET.SubElement(ground, "pose").text = f"{scenario.target.center.x} {scenario.target.center.y} {z-.07} 0 0 0"
    link = ET.SubElement(ground, "link", name="body")
    box_visual(link, "ground", "1000 1000 0.1", "0.38 0.46 0.39 1")
    carrier = ET.SubElement(world, "model", name="carrier_view")
    ET.SubElement(carrier, "static").text = "true"
    initial = scenario.carrier.initial.position
    ET.SubElement(carrier, "pose").text = f"{initial.x} {initial.y} {initial.z+.6} 0 0 0"
    link = ET.SubElement(carrier, "link", name="body")
    box_visual(link, "fuselage", "1.2 0.8 0.3", "0.1 0.35 0.85 1")
    box_visual(link, "arm_E", "2.6 0.13 0.12", "0.12 0.15 0.2 1")
    box_visual(link, "arm_N", "0.13 2.6 0.12", "0.12 0.15 0.2 1")
    for i, (x, y) in enumerate(((1.2,0),(-1.2,0),(0,1.2),(0,-1.2))):
        box_visual(link, f"rotor_{i}", ".7 .7 .035", "0.2 0.22 0.25 0.8", f"{x} {y} .15 0 0 0")
    payload = world.find("model[@name='payload']/link/visual")
    payload.find("geometry/sphere/radius").text = "0.3"
    material = ET.SubElement(payload, "material")
    for channel in ("ambient", "diffuse"):
        ET.SubElement(material, channel).text = "1 0.32 0.03 1"
    receiver = world.find("model[@name='receiver_marker']/link")
    material = ET.SubElement(receiver.find("visual"), "material")
    for channel in ("ambient", "diffuse"):
        ET.SubElement(material, channel).text = "0.1 0.95 0.3 1"
    # A raised visual rim makes the true receiver dimensions readable at distance.
    l, w = 2*scenario.target.half_along, 2*scenario.target.half_across
    for i, (size, x, y) in enumerate(((f"{l} .06 .12",0,-w/2),(f"{l} .06 .12",0,w/2),
                                     (f".06 {w} .12",-l/2,0),(f".06 {w} .12",l/2,0))):
        box_visual(receiver, f"rim_{i}", size, "1 1 1 1", f"{x} {y} .06 0 0 0")

    target = scenario.target.center
    center = (initial+target)*.5
    span = math.hypot(initial.x-target.x, initial.y-target.y)
    distance = max(25.0, span*1.2, abs(initial.z-target.z)*1.5)
    approach = scenario.target.approach
    lateral_x, lateral_y = -approach.y, approach.x
    camera = (center.x-lateral_x*distance, center.y-lateral_y*distance,
              max(initial.z,target.z)+distance*.25)
    pitch = math.atan2(camera[2]-center.z, distance)
    yaw = math.atan2(lateral_y, lateral_x)
    gui = ET.Element("gui")
    window = ET.SubElement(gui, "window")
    ET.SubElement(window, "width").text = "1100"
    ET.SubElement(window, "height").text = "720"
    ET.SubElement(window, "dialog_on_exit").text = "false"
    plugin = ET.SubElement(gui, "plugin", filename="MinimalScene", name="CCRP 3D View")
    props = ET.SubElement(plugin, "gz-gui")
    ET.SubElement(props, "title").text = "CCRP 3D View"
    ET.SubElement(props, "property", type="bool", key="showTitleBar").text = "false"
    ET.SubElement(props, "property", type="string", key="state").text = "docked"
    ET.SubElement(plugin, "engine").text = "ogre2"
    ET.SubElement(plugin, "scene").text = "scene"
    ET.SubElement(plugin, "ambient_light").text = "0.6 0.6 0.6"
    ET.SubElement(plugin, "background_color").text = "0.72 0.83 0.94"
    ET.SubElement(plugin, "camera_pose").text = " ".join(map(str, (*camera, 0, pitch, yaw)))
    for name in ("GzSceneManager", "InteractiveViewControl"):
        item = ET.SubElement(gui, "plugin", filename=name, name=name)
        props = ET.SubElement(item, "gz-gui")
        for key, value, kind in (("state","floating","string"),("width","5","double"),
                                 ("height","5","double"),("showTitleBar","false","bool")):
            ET.SubElement(props, "property", type=kind, key=key).text = value
    # gz-gui configuration files contain several top-level elements.
    config = Path(output)/"gui.config"
    config.write_text("<?xml version='1.0'?>\n"+"\n".join(ET.tostring(e, encoding="unicode") for e in gui), encoding="utf-8")
    return config


def stop_owned(process):
    if process.poll() is not None:
        return
    # start_new_session gives this GUI a new group, separate from all other apps.
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        process.wait(timeout=5)
        return
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait(timeout=5)


@contextmanager
def view(config, log, enabled, stop_file=None):
    if not enabled:
        yield None
        return
    with Path(log).open("w", encoding="utf-8") as stream:
        process = subprocess.Popen(["gz", "sim", "-g", "--gui-config", str(config)],
                                   stdout=stream, stderr=stream, start_new_session=True)
        try:
            deadline = time.monotonic()+5
            while time.monotonic()<deadline:
                if process.poll() is not None:
                    if process.returncode == 0:
                        break  # Closing the view also stops the owning trial.
                    raise RuntimeError("Gazebo view could not start; see "+str(log))
                if stop_file is not None and Path(stop_file).exists():
                    break
                time.sleep(.05)
            yield process
        finally:
            stop_owned(process)
