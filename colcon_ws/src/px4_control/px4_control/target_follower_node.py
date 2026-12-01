import rclpy
from rclpy.node import Node
from rclpy.qos import QoSProfile, ReliabilityPolicy, HistoryPolicy
from sensor_msgs.msg import Image
from px4_msgs.msg import OffboardControlMode, TrajectorySetpoint, VehicleCommand, VehicleLocalPosition, VehicleStatus
from cv_bridge import CvBridge
import cv2
import numpy as np
from ultralytics import YOLO
import math
import time

class TargetFollowerNode(Node):
    def __init__(self):
        super().__init__('target_follower_node')
        self.get_logger().info('Initializing YOLO + Depth Target Follower Node...')

        self.bridge = CvBridge()
        
        # Load lightweight YOLO model
        self.model = YOLO('yolo11n.pt')  
        self.target_class_id = 0  # COCO class ID (32 = sports ball / 0 = person)
        self.frame_count = 0
        self.colour_fails = 0

        qos = QoSProfile(
            reliability=ReliabilityPolicy.BEST_EFFORT,
            history=HistoryPolicy.KEEP_LAST,
            depth=1
        )

        # PX4 Publishers & Subscribers
        self.offboard_pub = self.create_publisher(OffboardControlMode, '/fmu/in/offboard_control_mode', qos)
        self.trajectory_pub = self.create_publisher(TrajectorySetpoint, '/fmu/in/trajectory_setpoint', qos)
        self.command_pub = self.create_publisher(VehicleCommand, '/fmu/in/vehicle_command', qos)

        self.local_pos_sub = self.create_subscription(VehicleLocalPosition, '/fmu/out/vehicle_local_position_v1', self.local_pos_cb, qos)
        self.status_sub = self.create_subscription(VehicleStatus, '/fmu/out/vehicle_status_v4', self.status_cb, qos)
        
        # Gazebo Camera Stream Subscriptions (RGB & Depth)
        self.image_sub = self.create_subscription(
            Image, 
            '/world/baylands/model/x500_depth_0/link/camera_link/sensor/IMX214/image', 
            self.image_cb, 
            qos
        )

        self.depth_sub = self.create_subscription(
            Image,
            '/depth_camera',  # UPDATED TO MATCH REAL GAZEBO TOPIC
            self.depth_cb,
            qos
        )

        # State Variables
        self.current_x = 0.0; self.current_y = 0.0; self.current_z = 0.0
        self.target_x = 0.0; self.target_y = 0.0; self.target_z = -2.5
        self.target_yaw = 0.0
        
        self.home_set = False
        self.mission_step = 'TAKEOFF'
        self.nav_state = 0
        self.offboard_counter = 0
        self.latest_depth_frame = None

        # Target lock state (ByteTrack ID + colour fingerprint for re-acquisition)
        self.target_id = None
        self.target_hist = None          # HSV histogram of the target's torso
        self.last_target_center = None   # (x, y) in pixels, where the target was last seen

        # Search Pattern State Variables
        self.last_seen_time = time.time()
        self.search_state = 'IDLE'  # 'IDLE', 'WAITING', 'SEARCH_YAW', 'SEARCH_ALTITUDE'
        self.search_start_yaw = 0.0
        self.yaw_rotated_total = 0.0
        self.base_search_z = -2.5
        self.altitude_step_dir = -1.0  # -1.0 = Climb in NED frame, 1.0 = Descend

        # High-frequency flight timer loop (20 Hz)
        self.timer = self.create_timer(0.05, self.timer_cb)

    def local_pos_cb(self, msg):
        self.current_x = msg.x; self.current_y = msg.y; self.current_z = msg.z
        if not self.home_set:
            self.target_x = msg.x
            self.target_y = msg.y
            self.home_set = True

    def status_cb(self, msg):
        self.nav_state = msg.nav_state

    def depth_cb(self, msg):
        # Store latest depth image (32FC1 float representation in meters)
        self.latest_depth_frame = self.bridge.imgmsg_to_cv2(msg, desired_encoding='passthrough')

    def get_people(self, boxes):
        if boxes.id is None:        # tracker has no confirmed tracks yet
            return []
        ids = boxes.id.int().cpu().tolist()
        xyxy = boxes.xyxy.cpu().numpy()
        return [(tid, *box) for tid, box in zip(ids, xyxy)]

    def torso_hist(self, frame, person):
        # Colour fingerprint of the shirt: hue histogram of the upper-middle of the box, centre strip only,
        # ignoring grey / dark pixels (road, shadows). Used to re-find the target after the tracker changes its ID.
        _, x1, y1, x2, y2 = person
        box_w, box_h = x2 - x1, y2 - y1
        crop = frame[int(y1 + 0.15 * box_h):int(y1 + 0.5 * box_h), int(x1 + 0.25 * box_w):int(x2 - 0.25 * box_w)]
        if crop.size == 0:
            return None
        hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
        mask = cv2.inRange(hsv, (0, 50, 40), (180, 255, 255))
        if cv2.countNonZero(mask) < 20:
            return None
        hist = cv2.calcHist([hsv], [0], mask, [36], [0, 180])
        return cv2.normalize(hist, hist, 1, 0, cv2.NORM_L1).flatten().astype(np.float32)

    def colour_distance(self, hist):
        # Bhattacharyya distance to the stored target colour: 0 = identical, 1 = completely different
        return cv2.compareHist(self.target_hist, hist, cv2.HISTCMP_BHATTACHARYYA)

    # Replace pick_target (and outfit_match) in your node class with these two methods.
    # Add to __init__:   self.frame_count = 0   and   self.colour_fails = 0
    # Needs this import at the top of the node file: cv2

    def outfit_score(self, frame, person):
        """1.0 or more = red shirt AND dark pants. If the legs are out of the frame, only the red shirt is checked."""
        tid, x1, y1, x2, y2 = person
        w, h = x2 - x1, y2 - y1
        x1, y1 = max(0, x1), max(0, y1)
        cut_off = y2 >= frame.shape[0] - 3       # box touches the bottom edge: target is close, legs not visible
        top, bottom = (0.15, 0.75) if cut_off else (0.22, 0.45)    # look at a taller area for the shirt then
        shirt = frame[int(y1 + top * h):int(y1 + bottom * h), int(x1 + 0.30 * w):int(x1 + 0.70 * w)]
        pants = frame[int(y1 + 0.55 * h):int(y1 + 0.85 * h), int(x1 + 0.25 * w):int(x1 + 0.75 * w)]
        if shirt.size == 0 or pants.size == 0:
            return 0.0
        hsv = cv2.cvtColor(shirt, cv2.COLOR_BGR2HSV)
        # Pure, strong red only (brown is around hue 10). Red wraps around, so it needs two ranges
        red = cv2.inRange(hsv, (0, 160, 40), (4, 255, 255)) | cv2.inRange(hsv, (175, 160, 40), (179, 255, 255))
        # Dark grey or black pants: little colour, or almost no light (saturated navy is rejected)
        pants_hsv = cv2.cvtColor(pants, cv2.COLOR_BGR2HSV)
        dark = cv2.inRange(pants_hsv, (0, 0, 0), (179, 60, 200)) | cv2.inRange(pants_hsv, (0, 0, 0), (179, 255, 20))
        red_part = cv2.countNonZero(red) / red.size
        dark_part = cv2.countNonZero(dark) / dark.size
        if red_part > 0.1:
            self.get_logger().info(f"ID {tid}: red shirt {red_part:.2f}, dark pants {dark_part:.2f}")
        if cut_off:
            return red_part / 0.35
        return min(red_part / 0.45, dark_part / 0.25)

    def pick_target(self, frame, people, img_center_x):
        check_colour = self.frame_count % 10 == 0
        self.frame_count += 1

        # Every frame: follow the person with the locked ID (no image processing)
        target = next((p for p in people if p[0] == self.target_id), None)
        if not check_colour:
            return target

        # Every 10th frame: is the locked person still wearing the target outfit?
        if target is not None and self.outfit_score(frame, target) >= 0.5:
            self.colour_fails = 0
            return target

        # Find or re-lock: full outfit match, closest to the image centre
        matches = [p for p in people if self.outfit_score(frame, p) >= 1.0]
        if matches:
            best = min(matches, key=lambda p: abs((p[1] + p[3]) / 2.0 - img_center_x))
            self.get_logger().info(f"Locked target: ID {self.target_id} -> {best[0]}")
            self.target_id, self.colour_fails = best[0], 0
            return best

        # Wrong colour and nobody else matches: allow one bad check, unlock on the second
        if target is not None:
            self.colour_fails += 1
            if self.colour_fails >= 2:
                self.get_logger().info(f"ID {self.target_id} failed the colour check twice, unlocking")
                self.target_id, self.colour_fails = None, 0
                return None
        return target

    def image_cb(self, msg):
        if self.mission_step != 'FOLLOWING':
            return

        depth_cx = None
        depth_cy = None
        depth_rgb_cx = None
        depth_rgb_cy = None

        frame = self.bridge.imgmsg_to_cv2(msg, desired_encoding='bgr8')
        h, w, _ = frame.shape
        img_center_x = w / 2.0
        img_center_y = h / 2.0

        # Run YOLO + ByteTrack (persist=True keeps the same ID for the same person between frames)
        results = self.model.track(frame, persist=True, classes=[self.target_class_id],
                                   conf=0.3, tracker="bytetrack.yaml", verbose=False)
        target_found = False
        target_distance = None

        people = self.get_people(results[0].boxes)   # [(track_id, x1, y1, x2, y2), ...]
        target_box = self.pick_target(frame, people, img_center_x)
        self.get_logger().info(f"YOLO {results[0].speed['inference']:.0f} ms | people: {len(people)} | target ID: {self.target_id}",
                               throttle_duration_sec=2.0)

        # Draw everyone: target in thick green, everybody else in thin grey
        for tid, x1, y1, x2, y2 in people:
            is_target = target_box is not None and tid == target_box[0]
            color = (0, 255, 0) if is_target else (150, 150, 150)
            label = "TARGET" if is_target else f"ID {tid} (ignored)"
            cv2.rectangle(frame, (int(x1), int(y1)), (int(x2), int(y2)), color, 2 if is_target else 1)
            cv2.putText(frame, label, (int(x1), max(15, int(y1) - 8)), cv2.FONT_HERSHEY_SIMPLEX, 0.5, color, 2)

        # Only the locked target drives the drone
        if target_box is not None:
            _, x1, y1, x2, y2 = target_box
            target_center_x = (x1 + x2) / 2.0
            target_center_y = (y1 + y2) / 2.0
            self.last_target_center = (target_center_x, target_center_y)

            # 1. Yaw Control (Center target horizontally)
            error_x = (target_center_x - img_center_x) / img_center_x
            yaw_gain = 0.05
            self.target_yaw += error_x * yaw_gain  

            # 2. Depth Distance Control (Maintain 3.0 Meters)
            if self.latest_depth_frame is None:
                self.get_logger().info("Depth frame NOT received yet! Check topic name or QoS.")
            else:
                depth = self.latest_depth_frame
                finite = depth[np.isfinite(depth)]
                if len(finite) > 0:
                    self.get_logger().info(
                        f"RGB shape={frame.shape}, "
                        f"Depth shape={depth.shape}, "
                        f"dtype={depth.dtype}, "
                        f"min={finite.min():.2f}, "
                        f"max={finite.max():.2f}"
                    )
                else:
                    self.get_logger().warning("Entire depth frame contains no finite values!")

                dh, dw = self.latest_depth_frame.shape

                # Cast to explicit integers for NumPy array indexing
                depth_cx = int(max(0, min(target_center_x, dw - 1)))
                depth_cy = int(max(0, min(target_center_y, dh - 1)))

                depth_rgb_cx = int(max(0, min(img_center_x, dw - 1)))
                depth_rgb_cy = int(max(0, min(img_center_y, dh - 1)))

                # Sample 11x11 patch around integer pixel coordinates
                depth_crop = self.latest_depth_frame[
                    max(0, depth_cy - 5):min(dh, depth_cy + 6),
                    max(0, depth_cx - 5):min(dw, depth_cx + 6)
                ]
                valid_depths = depth_crop[np.isfinite(depth_crop)]

                if len(valid_depths) > 0:
                    # 20th percentile targets the front surface of the object smoothly
                    target_distance = float(np.percentile(valid_depths, 20))

                    DESIRED_DISTANCE = 5.0
                    dist_error = target_distance - DESIRED_DISTANCE

                    # Lock altitude strictly to 2.0 meters (PX4 NED frame: Z = -2.0)
                    self.target_z = -2.0

                    # Proportional control with slightly higher speed limits
                    if abs(dist_error) > 0.20:
                        move_gain = 0.04      # Increased gain for faster acceleration (was 0.04)
                        MAX_STEP = 0.5       # Increased max step size for higher top speed (was 0.05)

                        # Clamp step between -MAX_STEP and MAX_STEP
                        step = np.clip(move_gain * dist_error, -MAX_STEP, MAX_STEP)

                        # Update position setpoints along heading vector
                        self.target_x += step * math.cos(self.target_yaw)
                        self.target_y += step * math.sin(self.target_yaw)
                        # Never let the setpoint get more than MAX_LEAD metres ahead of the real drone (prevents windup / overshoot)
                        MAX_LEAD = 1.5
                        self.target_x = float(np.clip(self.target_x, self.current_x - MAX_LEAD, self.current_x + MAX_LEAD))
                        self.target_y = float(np.clip(self.target_y, self.current_y - MAX_LEAD, self.current_y + MAX_LEAD))
                else:
                    self.get_logger().info("Target center depth pixels are all NaN / Inf!")
            target_found = True

        # Search & State Machine Handling
        now = time.time()
        status_text = 'SEARCHING...'
        text_color = (0, 0, 255)

        if self.search_state in ['SEARCHING', 'IDLE']:
            self.search_state = 'SEARCH_YAW'
            self.search_start_yaw = self.target_yaw
            self.yaw_rotated_total = 0.0
            status_text = "SEARCHING: Rotating 360 Deg..."
            text_color = (0, 165, 255)
        if target_found:
            self.last_seen_time = now
            self.search_state = 'TRACKING'
            dist_str = f"{target_distance:.2f}m" if target_distance else "N/A"
            status_text = f"LOCKED | Dist: {dist_str}"
            text_color = (0, 255, 0)
        else:
            time_since_lost = now - self.last_seen_time

            if time_since_lost < 2.0:
                self.search_state = 'WAITING'
                status_text = f"TARGET LOST! Waiting... ({2.0 - time_since_lost:.1f}s)"
                text_color = (0, 215, 255)
            
            elif self.search_state in ['TRACKING', 'WAITING']:
                self.search_state = 'SEARCH_YAW'
                self.search_start_yaw = self.target_yaw
                self.yaw_rotated_total = 0.0
                status_text = "SEARCHING: Rotating 360 Deg..."
                text_color = (0, 165, 255)

            elif self.search_state == 'SEARCH_YAW':
                yaw_step = -0.03
                self.target_yaw += yaw_step
                self.yaw_rotated_total += abs(yaw_step)

                if self.target_yaw > math.pi: self.target_yaw -= 2 * math.pi
                if self.target_yaw < -math.pi: self.target_yaw += 2 * math.pi

                if self.yaw_rotated_total >= 2 * math.pi:
                    self.search_state = 'SEARCH_ALTITUDE'
                    self.base_search_z = self.target_z
                    status_text = "SEARCHING: Adjusting Altitude..."
                    text_color = (0, 0, 255)
                else:
                    status_text = f"SEARCHING 360: {(self.yaw_rotated_total / (2 * math.pi)) * 100:.0f}%"
                    text_color = (0, 165, 255)

            elif self.search_state == 'SEARCH_ALTITUDE':
                altitude_shift = 1.0 * self.altitude_step_dir
                self.target_z = self.base_search_z + altitude_shift

                self.search_state = 'SEARCH_YAW'
                self.yaw_rotated_total = 0.0
                self.altitude_step_dir *= -1.0
                status_text = f"SEARCHING: New Altitude ({abs(self.target_z):.1f}m)"
                text_color = (0, 0, 255)

        # -----------------------------
        # Depth Visualization (Fixed)
        # -----------------------------
        depth = self.latest_depth_frame

        if depth is not None:
            depth_vis = depth.copy()
            valid = np.isfinite(depth_vis)

            if np.any(valid):
                # 1. Cap visualization range to operational distance (0.1m - 10.0m)
                MIN_VIS_DEPTH = 0.1
                MAX_VIS_DEPTH = 10.0

                # 2. Clip depth map to eliminate sky/background outliers
                depth_clipped = np.clip(depth_vis, MIN_VIS_DEPTH, MAX_VIS_DEPTH)
                
                # Replace invalid/NaN/Inf values with max depth for clean visualization
                depth_clipped[~valid] = MAX_VIS_DEPTH

                # 3. Normalize to 0-255 & invert so CLOSE = RED (255) and FAR = BLUE (0)
                depth_normalized = 255 - (
                    (depth_clipped - MIN_VIS_DEPTH) / (MAX_VIS_DEPTH - MIN_VIS_DEPTH) * 255.0
                )
                depth_uint8 = depth_normalized.astype(np.uint8)

                # 4. Apply Colormap
                depth_colormap = cv2.applyColorMap(depth_uint8, cv2.COLORMAP_JET)

                # Mark the depth pixel corresponding to YOLO target
                if depth_cx is not None and depth_cy is not None:
                    sampled_depth = depth[depth_cy, depth_cx]

                    if np.isfinite(sampled_depth):
                        depth_text = f"{sampled_depth:.2f} m"
                    else:
                        depth_text = "NaN / Inf"

                    # cv2.putText(
                    #     depth_colormap, depth_text, (20, 65),
                    #     cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 255), 2
                    # )

                    # cv2.circle(depth_colormap, (depth_cx, depth_cy), 8, (255, 255, 255), -1)

                    # cv2.putText(
                    #     depth_colormap, f"Target: ({depth_cx}, {depth_cy})", (20, 35),
                    #     cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 255), 2
                    # )

                cv2.imshow("Depth Camera", depth_colormap)
                cv2.waitKey(1)
                
        cv2.putText(frame, status_text, (30, 50), cv2.FONT_HERSHEY_SIMPLEX, 0.8, text_color, 2)
        cv2.imshow("YOLO Depth Tracking Stream", frame)
        cv2.waitKey(1)

    def timer_cb(self):
        self.publish_offboard_mode()
        if not self.home_set: return

        if self.offboard_counter < 60:
            self.publish_trajectory(self.current_x, self.current_y, self.current_z, 0.0)
            self.offboard_counter += 1
            return

        if self.mission_step == 'TAKEOFF':
            self.publish_trajectory(self.target_x, self.target_y, -2.5, 0.0)
            if self.nav_state != 14:
                self.send_cmd(VehicleCommand.VEHICLE_CMD_DO_SET_MODE, 1.0, 6.0)
                self.send_cmd(VehicleCommand.VEHICLE_CMD_COMPONENT_ARM_DISARM, 1.0)

            if abs(self.current_z - (-2.5)) < 0.2:
                self.get_logger().info('Takeoff complete. Target Tracking Active!')
                self.mission_step = 'FOLLOWING'
                self.last_seen_time = time.time()

        elif self.mission_step == 'FOLLOWING':
            self.publish_trajectory(self.target_x, self.target_y, self.target_z, self.target_yaw)

    def publish_offboard_mode(self):
        msg = OffboardControlMode()
        msg.timestamp = 0
        msg.position = True
        self.offboard_pub.publish(msg)

    def send_cmd(self, command, param1=0.0, param2=0.0):
        msg = VehicleCommand()
        msg.timestamp = 0; msg.command = command
        msg.param1 = param1; msg.param2 = param2
        msg.target_system = 1; msg.target_component = 1; msg.from_external = True
        self.command_pub.publish(msg)

    def publish_trajectory(self, x, y, z, yaw):
        msg = TrajectorySetpoint()
        msg.timestamp = 0; msg.position = [x, y, z]; msg.yaw = yaw
        self.trajectory_pub.publish(msg)

def main(args=None):
    rclpy.init(args=args)
    node = TargetFollowerNode()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        cv2.destroyAllWindows()
        node.destroy_node()
        if rclpy.ok(): rclpy.shutdown()

if __name__ == '__main__':
    main()