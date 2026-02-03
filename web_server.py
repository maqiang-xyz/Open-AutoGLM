import os
import shutil
import sys
from threading import Lock, Event

from flask import Flask, render_template, request
from flask_socketio import SocketIO, emit

from phone_agent import PhoneAgent
from phone_agent.agent import AgentConfig, StepResult
from phone_agent.agent_ios import IOSAgentConfig, IOSPhoneAgent
from phone_agent.device_factory import DeviceType, get_device_factory, set_device_type
from phone_agent.model import ModelConfig

# Initialize Flask app and SocketIO
app = Flask(__name__)
app.config['SECRET_KEY'] = 'secret!'
socketio = SocketIO(app, async_mode='threading')

# Global agent instance and thread lock
agent: PhoneAgent | None = None
thread = None
thread_lock = Lock()
stop_event = Event()

def check_adb():
    """Check if ADB is available and print debug info."""
    adb_path = shutil.which("adb")
    print(f"DEBUG: ADB path: {adb_path}")
    print(f"DEBUG: PATH: {os.environ.get('PATH')}")
    
    if not adb_path:
        # Try to find adb in common locations and add to PATH
        common_paths = [
            os.path.expanduser("~/Library/Android/sdk/platform-tools"),
            os.path.expanduser("~/AppData/Local/Android/Sdk/platform-tools"),
            "/usr/local/bin",
            "/opt/homebrew/bin",
            # Add potential user specific paths
            os.path.expanduser("~/Downloads/platform-tools"),
            os.path.expanduser("~/platform-tools"),
        ]
        
        # Check ANDROID_HOME or ANDROID_SDK_ROOT
        android_home = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT")
        if android_home:
            common_paths.append(os.path.join(android_home, "platform-tools"))

        for path in common_paths:
            if os.path.exists(os.path.join(path, "adb")):
                print(f"DEBUG: Found ADB at {path}, adding to PATH")
                os.environ["PATH"] += os.pathsep + path
                return True
        
        # If still not found, try to find 'platform-tools' in current directory or parent directories
        current_dir = os.getcwd()
        for _ in range(3): # Check up to 3 levels up
            potential_path = os.path.join(current_dir, "platform-tools")
            if os.path.exists(os.path.join(potential_path, "adb")):
                print(f"DEBUG: Found ADB at {potential_path}, adding to PATH")
                os.environ["PATH"] += os.pathsep + potential_path
                return True
            current_dir = os.path.dirname(current_dir)

        print("ERROR: ADB not found in PATH or common locations.")
        print("Please ensure 'adb' is in your PATH or set ANDROID_HOME environment variable.")
        return False
    return True

def init_agent():
    global agent
    
    if not check_adb():
        print("WARNING: ADB check failed. Agent might not work correctly.")
    
    base_url = os.getenv("PHONE_AGENT_BASE_URL", "https://open.bigmodel.cn/api/paas/v4")
    model_name = os.getenv("PHONE_AGENT_MODEL", "autoglm-phone")
    api_key = os.getenv("PHONE_AGENT_API_KEY", "83fcc1c4dea54892b0998b07542b856e.mVQJinb9et7douAZ")
    max_steps = int(os.getenv("PHONE_AGENT_MAX_STEPS", "100"))
    device_id = os.getenv("PHONE_AGENT_DEVICE_ID")
    lang = os.getenv("PHONE_AGENT_LANG", "cn")
    device_type_str = os.getenv("PHONE_AGENT_DEVICE_TYPE", "adb")
    
    device_type = DeviceType.ADB
    if device_type_str == "hdc":
        device_type = DeviceType.HDC
    elif device_type_str == "ios":
        device_type = DeviceType.IOS
        
    if device_type != DeviceType.IOS:
        set_device_type(device_type)
        
    model_config = ModelConfig(
        base_url=base_url,
        model_name=model_name,
        api_key=api_key,
        lang=lang,
    )
    
    if device_type == DeviceType.IOS:
        wda_url = os.getenv("PHONE_AGENT_WDA_URL", "http://localhost:8100")
        agent_config = IOSAgentConfig(
            max_steps=max_steps,
            wda_url=wda_url,
            device_id=device_id,
            verbose=True,
            lang=lang,
        )
        agent = IOSPhoneAgent(
            model_config=model_config,
            agent_config=agent_config,
        )
    else:
        agent_config = AgentConfig(
            max_steps=max_steps,
            device_id=device_id,
            verbose=True,
            lang=lang,
        )
        agent = PhoneAgent(
            model_config=model_config,
            agent_config=agent_config,
        )
    
    print(f"Agent initialized with device type: {device_type}")

@app.route('/')
def index():
    return render_template('index.html')

@socketio.on('connect')
def on_connect():
    print('Client connected')

@socketio.on('disconnect')
def on_disconnect():
    print('Client disconnected')

@socketio.on('json')
def handle_json(json):
    if json['type'] == 'task':
        global thread
        with thread_lock:
            if thread is None:
                thread = socketio.start_background_task(process_task, json['content'])
    elif json['type'] == 'stop':
        print("Stop request received.")
        stop_event.set()


def process_task(task: str):
    global agent, thread
    
    if not agent:
        socketio.emit('json', {'type': 'error', 'content': 'Agent not initialized'})
        return

    socketio.emit('json', {'type': 'status', 'content': 'Running'})
    
    # Reset stop event
    stop_event.clear()
    
    try:
        agent.reset()
        
        # Check stop before starting
        if stop_event.is_set():
            socketio.emit('json', {'type': 'result', 'content': 'Task stopped by user'})
            return

        # First step
        step_result = agent.step(task)
        send_step_update(step_result)
        
        while not step_result.finished and agent.step_count < agent.agent_config.max_steps:
            # Check for stop signal
            if stop_event.is_set():
                socketio.emit('json', {'type': 'result', 'content': 'Task stopped by user'})
                break

            # Execute next step
            step_result = agent.step()
            send_step_update(step_result)
            
            socketio.sleep(0.1) # Yield to other coroutines
            
        if not stop_event.is_set():
            if step_result.finished:
                socketio.emit('json', {
                    'type': 'result', 
                    'content': step_result.message or "Task completed"
                })
            else:
                socketio.emit('json', {
                    'type': 'result', 
                    'content': "Max steps reached"
                })
            
    except Exception as e:
        import traceback
        traceback.print_exc()
        socketio.emit('json', {'type': 'error', 'content': str(e)})
    finally:
        socketio.emit('json', {'type': 'status', 'content': 'Idle'})
        with thread_lock:
            thread = None

def send_step_update(step_result: StepResult):
    if step_result.thinking:
        socketio.emit('json', {'type': 'thinking', 'content': step_result.thinking})
    
    if step_result.action:
        socketio.emit('json', {'type': 'action', 'content': step_result.action})
        
    try:
        device_factory = get_device_factory()
        device_id = agent.agent_config.device_id
        screenshot = device_factory.get_screenshot(device_id)
        if screenshot and screenshot.base64_data:
            socketio.emit('json', {'type': 'screenshot', 'content': screenshot.base64_data})
    except Exception as e:
        print(f"Failed to get screenshot: {e}")

if __name__ == '__main__':
    init_agent()
    socketio.run(app, host='0.0.0.0', port=8000, debug=True, allow_unsafe_werkzeug=True)
