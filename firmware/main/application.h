#ifndef _APPLICATION_H_
#define _APPLICATION_H_

#include <freertos/FreeRTOS.h>
#include <freertos/event_groups.h>
#include <freertos/task.h>
#include <esp_timer.h>

#include <string>
#include <mutex>
#include <deque>
#include <memory>
#include <atomic>

#include "protocol.h"
#include "ota.h"
#include "audio_service.h"
#if CONFIG_BOARD_TYPE_STACKCHAN
#include "camera_stream_protocol.h"
#endif
#include "listening_profile.h"
#include "device_state.h"
#include "device_state_machine.h"

// Main event bits
#define MAIN_EVENT_SCHEDULE             (1 << 0)
#define MAIN_EVENT_SEND_AUDIO           (1 << 1)
#define MAIN_EVENT_WAKE_WORD_DETECTED   (1 << 2)
#define MAIN_EVENT_VAD_CHANGE           (1 << 3)
#define MAIN_EVENT_ERROR                (1 << 4)
#define MAIN_EVENT_ACTIVATION_DONE      (1 << 5)
#define MAIN_EVENT_CLOCK_TICK           (1 << 6)
#define MAIN_EVENT_NETWORK_CONNECTED    (1 << 7)
#define MAIN_EVENT_NETWORK_DISCONNECTED (1 << 8)
#define MAIN_EVENT_TOGGLE_CHAT          (1 << 9)
#define MAIN_EVENT_START_LISTENING      (1 << 10)
#define MAIN_EVENT_STOP_LISTENING       (1 << 11)
#define MAIN_EVENT_STATE_CHANGED        (1 << 12)
#define MAIN_EVENT_PLAYBACK_DRAIN       (1 << 13)


enum AecMode {
    kAecOff,
    kAecOnDeviceSide,
    kAecOnServerSide,
};

class Application {
public:
    static Application& GetInstance() {
        static Application instance;
        return instance;
    }
    // Delete copy constructor and assignment operator
    Application(const Application&) = delete;
    Application& operator=(const Application&) = delete;

    /**
     * Initialize the application
     * This sets up display, audio, network callbacks, etc.
     * Network connection starts asynchronously.
     */
    void Initialize();

    /**
     * Run the main event loop
     * This function runs in the main task and never returns.
     * It handles all events including network, state changes, and user interactions.
     */
    void Run();

    DeviceState GetDeviceState() const { return state_machine_.GetState(); }
    bool IsVoiceDetected() const { return audio_service_.IsVoiceDetected(); }
    std::string GetConnectedGatewayUrl() const {
        return protocol_ ? protocol_->GetConnectedUrl() : "";
    }
    
    /**
     * Request state transition
     * Returns true if transition was successful
     */
    bool SetDeviceState(DeviceState state);

    /**
     * Schedule a callback to be executed in the main task
     */
    void Schedule(std::function<void()>&& callback);

    /**
     * Alert with status, message, emotion and optional sound
     */
    void Alert(const char* status, const char* message, const char* emotion = "", const std::string_view& sound = "");
    void DismissAlert();

    void AbortSpeaking(AbortReason reason);

    /**
     * Toggle chat state (event-based, thread-safe)
     * Sends MAIN_EVENT_TOGGLE_CHAT to be handled in Run()
     */
    void ToggleChatState();

    /**
     * Start listening (event-based, thread-safe)
     * Sends MAIN_EVENT_START_LISTENING to be handled in Run()
     */
    void StartListening(ListeningProfile profile = kListeningProfileVoice, bool continuous = false);

    /**
     * True while the current listening session was started by the server
     * with ``"continuous": true`` (gateway voice mode). Such a session runs
     * until the server sends stop: boards skip their idle listening timeout
     * and no popup cue is played when it starts.
     */
    bool IsListeningContinuous() const { return listening_continuous_.load(std::memory_order_acquire); }

    /**
     * Stop listening (event-based, thread-safe)
     * Sends MAIN_EVENT_STOP_LISTENING to be handled in Run()
     */
    void StopListening();

    void Reboot();
    void WakeWordInvoke(const std::string& wake_word);
    bool UpgradeFirmware(const std::string& url, const std::string& version = "");
    bool CanEnterSleepMode();
    void SendMcpMessage(const std::string& payload);
    // Main-task-only fast path for a tool reply whose callback was already
    // marshalled by McpServer::DoToolCall. Other callers must use the
    // thread-safe SendMcpMessage entry point above.
    void SendMcpMessageFromMainTask(const std::string& payload);
    void SendStackChanEvent(const char* event_type, const char* subtype, uint64_t duration_ms);
#if CONFIG_BOARD_TYPE_STACKCHAN
    void SendCameraJpeg(
        const CameraStreamMetadata& metadata,
        const uint8_t* jpeg,
        size_t jpeg_size
    );
    void QuiesceCameraPackets();
#endif

    // Phase 4.5 avatar: thread-safe generic WS text frame send.
    // Wraps Protocol::SendText through the main-task Schedule for the
    // same thread-safety reasons as SendMcpMessage. Intended for board-
    // initiated notifications such as avatar_set_loaded.
    void SendJsonString(const std::string& json_str);
    void SetAecMode(AecMode mode);
    AecMode GetAecMode() const { return aec_mode_; }
    void PlaySound(const std::string_view& sound);
    AudioService& GetAudioService() { return audio_service_; }
    
    /**
     * Reset protocol resources (thread-safe)
     * Can be called from any task to release resources allocated after network connected
     * This includes closing audio channel, resetting protocol and ota objects
     */
    void ResetProtocol();

private:
    Application();
    ~Application();

    std::mutex mutex_;
    std::deque<std::function<void()>> main_tasks_;
    std::mutex protocol_mutex_;
    std::unique_ptr<Protocol> protocol_;
    EventGroupHandle_t event_group_ = nullptr;
    esp_timer_handle_t clock_timer_handle_ = nullptr;
    esp_timer_handle_t playback_drain_timer_ = nullptr;
    std::atomic<bool> tts_stop_pending_{false};
    DeviceStateMachine state_machine_;
    ListeningMode listening_mode_ = kListeningModeAutoStop;
    std::atomic<ListeningProfile> pending_listening_profile_{kListeningProfileVoice};
    std::atomic<uint32_t> pending_listening_generation_{0};
    std::atomic<bool> pending_listening_continuous_{false};
    std::atomic<bool> listening_continuous_{false};
    std::atomic<uint32_t> listening_request_generation_{0};
    ListeningProfile listening_profile_ = kListeningProfileVoice;
    AecMode aec_mode_ = kAecOff;
    std::string last_error_message_;
    AudioService audio_service_;
    std::unique_ptr<Ota> ota_;
#if CONFIG_BOARD_TYPE_STACKCHAN
    CameraPacketSendLaneOwner camera_packet_send_lane_;
#endif

    bool has_server_time_ = false;
    bool aborted_ = false;
    bool assets_version_checked_ = false;
    bool play_popup_on_listening_ = false;  // Flag to play popup sound after state changes to listening
    int clock_ticks_ = 0;
    TaskHandle_t activation_task_handle_ = nullptr;


    // Event handlers
    void HandleStateChangedEvent();
    void FinishTtsPlaybackIfDrained();
    void CancelPendingTtsStop();
    void HandleToggleChatEvent();
    void HandleStartListeningEvent();
    void HandleStopListeningEvent();
    void HandleNetworkConnectedEvent();
    void HandleNetworkDisconnectedEvent();
    void HandleActivationDoneEvent();
    void HandleWakeWordDetectedEvent();
    uint32_t BeginListeningRequest(ListeningProfile profile, bool continuous = false);
    void InvalidatePendingListeningRequest();
    bool IsListeningRequestCurrent(uint32_t generation) const;
    void ContinueOpenAudioChannel(ListeningMode mode, uint32_t generation);
    void ContinueWakeWordInvoke(const std::string& wake_word, uint32_t generation);
#if CONFIG_BOARD_TYPE_STACKCHAN
    bool SendCameraPacket(const CameraStreamPacket& packet);
#endif

    // Activation task (runs in background)
    void ActivationTask();

    // Helper methods
    void CheckAssetsVersion();
    void CheckNewVersion();
    void InitializeProtocol();
    void ShowActivationCode(const std::string& code, const std::string& message);
    void SetListeningMode(ListeningMode mode);
    ListeningMode GetDefaultListeningMode() const;
    
    // State change handler called by state machine
    void OnStateChanged(DeviceState old_state, DeviceState new_state);
};


class TaskPriorityReset {
public:
    TaskPriorityReset(BaseType_t priority) {
        original_priority_ = uxTaskPriorityGet(NULL);
        vTaskPrioritySet(NULL, priority);
    }
    ~TaskPriorityReset() {
        vTaskPrioritySet(NULL, original_priority_);
    }

private:
    BaseType_t original_priority_;
};

#endif // _APPLICATION_H_
