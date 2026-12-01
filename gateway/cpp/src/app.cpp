#include "app.hpp"

#include <stdexcept>

#include "camera/mock_producer.hpp"
#include "camera/oak_producer.hpp"

namespace gw::embedded {

extern const std::string_view openapi_json;

}  // namespace gw::embedded

namespace gw {

namespace {

std::unique_ptr<CameraProducer> create_camera_producer(
    const Settings& settings,
    CameraService& camera
) {
    if (settings.camera_provider == "mock") {
        return std::make_unique<MockCameraProducer>(camera);
    }

    OakConfig config;

    config.ip = settings.camera_ip;
    config.fps = settings.camera_fps;
    config.width = static_cast<int>(settings.camera_rgb_width);
    config.height = static_cast<int>(settings.camera_rgb_height);
    config.undistort = settings.camera_undistort;
    config.ir_dot_intensity = settings.camera_ir_dot_intensity;
    config.temporal_filter = settings.camera_temporal_filter;
    config.spatial_filter = settings.camera_spatial_filter;
    config.depth_decimation = static_cast<int>(settings.camera_depth_decimation);

    auto connector = create_depthai_connector(config);

    if (!connector) {
        throw std::runtime_error(
            "Camera provider 'oak' needs a gateway built with depthai-core (GATEWAY_WITH_DEPTHAI); "
            "use GATEWAY_CAMERA_PROVIDER=mock"
        );
    }

    return std::make_unique<OakCameraProducer>(
        camera,
        std::move(connector),
        config.fps,
        config.width,
        config.height
    );
}

}  // namespace

App::App(
    Settings settings_value
)
    : settings(std::move(settings_value)),
      registry(
          settings.auth_clients_file,
          settings.auth_clients
      ),
      control(
          settings.control_lease_seconds,
          settings.control_contention_seconds,
          settings.control_startup_grace_seconds
      ),
      auth(registry, settings.security_mode == "development", control),
      camera(events),
      camera_producer(create_camera_producer(settings, camera)),
      calibration(settings.calibration_file),
      robot(create_robot_service(settings)),
      rws(
          settings.robot_host,
          settings.rws_port,
          settings.rws_user,
          settings.rws_password,
          settings.rws_timeout
      ),
      motion(
          rws,
          settings.rws_move_timeout,
          settings.rws_safe_zone_min,
          settings.rws_safe_zone_max,
          rws::MotionSpeed{
              settings.rws_default_speed,
              settings.rws_default_acceleration,
              settings.rws_default_ramp,
          }
      ),
      queue(motion),
      heartbeat(
          rws,
          settings.rws_heartbeat_timeout,
          [this](rws::Arm arm) {
              events.publish(
                  "robot.status",
                  http::Json{
                      {"connected", true},
                      {"state", "auto_home"},
                      {"arm", rws::arm_name(arm)},
                  }
              );
          }
      ),
      started(std::chrono::steady_clock::now()) {
    add_routes();
}

App::~App() {
    stop();
}

void App::start() {
    heartbeat.start();
    camera_producer->start();
}

void App::stop() {
    heartbeat.stop();

    if (camera_producer) {
        camera_producer->stop();
    }
}

void App::add_routes() {
    //
    // FastAPI serves the schema outside the API prefix.
    //
    router_.get(
        "/openapi.json",
        [](http::Request&) {
            http::Response response;

            response.body = std::string(embedded::openapi_json);

            return response;
        }
    );

    add_health_routes(*this, router_);
    add_control_routes(*this, router_);
    add_robot_routes(*this, router_);
    add_event_routes(*this, router_);
    add_camera_routes(*this, router_);
    add_calibration_routes(*this, router_);
    add_arm_routes(*this, router_);
    add_rapid_routes(*this, router_);
    add_motion_routes(*this, router_);
}

}  // namespace gw
