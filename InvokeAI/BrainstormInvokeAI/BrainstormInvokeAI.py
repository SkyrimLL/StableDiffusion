import os
import re
import sys
import json
import time
import argparse
import random
import threading
import tempfile
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
from colorama import Fore, Style, init
import yaml
import requests
from dotenv import load_dotenv
from plyer import notification
import traceback

# Initialize colorama for Windows
init(autoreset=True)

CONFIG_FILE = os.path.join(os.path.dirname(__file__), "config.yaml")
PAGE_TEMPLATE_FILE = os.path.join(os.path.dirname(__file__), "templates", "index.html")
MODEL_ERRORS_FILE = os.path.join(os.path.dirname(__file__), "data", "model_errors.json")
ENV_FILE = os.path.join(os.path.dirname(__file__), ".env")


def load_env_file(path):
    """Loads secrets such as INVOKEAI_EMAIL/INVOKEAI_PASSWORD from a local .env file.

    Variables already set in the process environment take precedence.
    """
    if not os.path.exists(path):
        return False
    load_dotenv(path, override=False)
    print(f">> Loaded environment variables from {path}")
    return True


class ModelErrorLog:
    """Persists model failures without discarding entries from previous runs."""

    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()

    def record(self, context, details):
        entry = {
            "timestamp": datetime.now().astimezone().isoformat(),
            **context,
            **details,
        }
        with self._lock:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            entries = []
            if os.path.exists(self.path):
                with open(self.path, 'r', encoding='utf-8') as source:
                    entries = json.load(source)
                if not isinstance(entries, list):
                    raise ValueError(f"Expected a JSON array in {self.path}")
            entries.append(entry)
            temporary_path = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode='w', encoding='utf-8', dir=os.path.dirname(self.path),
                    suffix='.tmp', delete=False
                ) as target:
                    temporary_path = target.name
                    json.dump(entries, target, indent=2)
                    target.flush()
                    os.fsync(target.fileno())
                os.replace(temporary_path, self.path)
            finally:
                if temporary_path and os.path.exists(temporary_path):
                    os.remove(temporary_path)
        print(f"Model error recorded in: {self.path}")


class InvokeAuthError(requests.RequestException):
    """Raised when InvokeAI multi-user authentication fails."""


class InvokeAIClient:
    """HTTP adapter for InvokeAI that adds JWT auth when multi-user mode is enabled.

    Without credentials it sends anonymous requests (single-user servers).
    """

    def __init__(self, auth_api_url=None, email=None, password=None):
        self.auth_api_url = auth_api_url
        self.email = email
        self.password = password
        self._token = None
        self._lock = threading.Lock()

    @classmethod
    def from_config(cls, config):
        """Builds a client; INVOKEAI_EMAIL / INVOKEAI_PASSWORD env vars override config."""
        return cls(
            auth_api_url=config.get('invoke_ai_api'),
            email=os.environ.get('INVOKEAI_EMAIL') or config.get('invoke_ai_email'),
            password=os.environ.get('INVOKEAI_PASSWORD') or config.get('invoke_ai_password'),
        )

    @property
    def has_credentials(self):
        return bool(self.auth_api_url and self.email and self.password)

    def _login(self):
        response = requests.post(
            f"{self.auth_api_url}/auth/login",
            json={"email": self.email, "password": self.password, "remember_me": True},
            timeout=10,
        )
        if response.status_code != 200:
            raise InvokeAuthError(
                f"InvokeAI login failed for {self.email}: "
                f"{response.status_code} - {response.text}"
            )
        self._token = response.json()["token"]

    def _auth_headers(self, refresh=False):
        if not self.has_credentials:
            return {}
        with self._lock:
            if refresh or not self._token:
                self._login()
            return {"Authorization": f"Bearer {self._token}"}

    def request(self, method, url, **kwargs):
        """Sends a request, re-authenticating once if the token was rejected."""
        extra_headers = kwargs.pop('headers', None) or {}
        send = getattr(requests, method)
        response = send(url, headers={**extra_headers, **self._auth_headers()}, **kwargs)
        if response.status_code == 401 and self.has_credentials:
            response = send(
                url, headers={**extra_headers, **self._auth_headers(refresh=True)}, **kwargs
            )
        return response

    def get(self, url, **kwargs):
        return self.request('get', url, **kwargs)

    def post(self, url, **kwargs):
        return self.request('post', url, **kwargs)


def _client_or_default(client):
    return client if client is not None else InvokeAIClient()


def describe_http_failure(status_code):
    """Adds a hint for auth failures, which InvokeAI 7 multi-user mode produces."""
    if status_code == 401:
        return (f"{status_code} (unauthorized - InvokeAI multi-user mode is enabled; set "
                f"invoke_ai_email/invoke_ai_password in config.yaml or "
                f"INVOKEAI_EMAIL/INVOKEAI_PASSWORD in .env or the environment)")
    return str(status_code)


def get_batch_errors(batch_id, api_url, client=None):
    """Retrieves the server's error details, which batch status omits."""
    client = _client_or_default(client)
    try:
        response = client.get(f"{api_url}/queue/default/list_all", timeout=10)
        response.raise_for_status()
        items = response.json()
        if not isinstance(items, list):
            raise ValueError("Expected a list of queue items")
        errors = [
            {key: item.get(key) for key in (
                "item_id", "session_id", "error_type", "error_message", "error_traceback"
            )}
            for item in items
            if item.get("batch_id") == batch_id and item.get("status") == "failed"
        ]
        if errors:
            for error in errors:
                print(
                    f"{Fore.RED}Batch {batch_id}, item {error['item_id']}: "
                    f"{error['error_type']}: {error['error_message']}{Style.RESET_ALL}"
                )
            return {"job_errors": errors}
        message = f"No failed queue item details available for batch {batch_id}"
    except (requests.RequestException, ValueError, TypeError, AttributeError) as exc:
        message = f"Could not retrieve error details for batch {batch_id}: {exc}"
    print(f"{Fore.YELLOW}{message}{Style.RESET_ALL}")
    return {"error_details_unavailable": message}

# Schema describing every editable config option exposed by the web UI form.
# Adding a new field here is all that is needed to surface it in the form and
# to coerce it correctly on save (Open/Closed: no handler changes required).
CONFIG_FIELDS = [
    {"key": "invoke_ai_api", "label": "InvokeAI API URL (v1)", "type": "text", "value_type": "str",
     "section": "Benchmark",
     "help": "Base URL for the InvokeAI v1 API (queueing/monitoring)."},
    {"key": "invoke_ai_api_v2", "label": "InvokeAI API URL (v2)", "type": "text", "value_type": "str",
     "help": "Base URL for the InvokeAI v2 API (model listing)."},
    {"key": "invoke_ai_email", "label": "InvokeAI Login Email", "type": "text", "value_type": "str",
     "help": "Required when InvokeAI multi-user mode is enabled (v7+). Blank = anonymous. "
                  "INVOKEAI_EMAIL from env or .env overrides."},
    {"key": "invoke_ai_password", "label": "InvokeAI Login Password", "type": "password", "value_type": "str",
          "help": "Password for the login email. INVOKEAI_PASSWORD from env or .env overrides (preferred)."},
    {"key": "default_prompt", "label": "Default Prompt", "type": "textarea", "value_type": "str",
     "help": "Prompt used for every model when none is passed on the command line."},
    {"key": "positive_prompt", "label": "Positive Prompt Additions", "type": "text", "value_type": "str",
     "help": "Appended to the prompt to steer style/quality."},
    {"key": "negative_prompt", "label": "Negative Prompt", "type": "textarea", "value_type": "str",
     "help": "Concepts to avoid in generated images."},
    {"key": "logs_path", "label": "Logs Path", "type": "text", "value_type": "str",
     "help": "Directory where benchmark result JSON files are written."},
    {"key": "base_filter", "label": "Base Model Filter", "type": "text", "value_type": "str",
     "help": "Only benchmark models of this base type (e.g. sdxl, sd-1). Blank = all."},
    {"key": "use_all_models", "label": "Use All Models", "type": "checkbox", "value_type": "bool",
     "default": False,
     "help": "Use every model matching the base filter, ignoring Max Models and Randomize Models. Off by default."},
    {"key": "max_models", "label": "Max Models", "type": "number", "value_type": "int",
     "help": "Maximum number of models to benchmark when Use All Models is off. Blank or 0 = all."},
    {"key": "randomize_models", "label": "Randomize Models", "type": "checkbox", "value_type": "bool",
     "default": True,
     "help": "Randomly select models instead of taking the first N when Use All Models is off. On by default."},
    {"key": "iterations", "label": "Iterations per Model", "type": "number", "value_type": "int",
     "help": "How many times each model is tested."},
    {"key": "width", "label": "Width", "type": "number", "value_type": "int", "help": "Image width in pixels."},
    {"key": "height", "label": "Height", "type": "number", "value_type": "int", "help": "Image height in pixels."},
    {"key": "steps", "label": "Steps", "type": "number", "value_type": "int", "help": "Denoising steps."},
    {"key": "cfg_scale", "label": "CFG Scale", "type": "number", "value_type": "float", "step": "0.1",
     "help": "Classifier-free guidance scale."},
    {"key": "scheduler", "label": "Scheduler", "type": "text", "value_type": "str",
     "help": "Sampler/scheduler name (e.g. dpmpp_sde)."},
    {"key": "vae_override", "label": "VAE Override", "type": "text", "value_type": "str",
     "help": "Replace the model's bundled VAE with this named VAE. Blank = default."},
    {"key": "seed", "label": "Seed", "type": "number", "value_type": "int",
     "help": "Fixed seed for reproducible results. Blank = random each run."},
    {"key": "batch_timeout", "label": "Batch Timeout (s)", "type": "number", "value_type": "int",
     "help": "Max seconds to wait for a single batch before skipping."},
    {"key": "max_retries", "label": "Max Retries", "type": "number", "value_type": "int",
     "help": "Consecutive errors tolerated before skipping a batch."},
    {"key": "server_port", "label": "Server Port", "type": "number", "value_type": "int",
     "section": "Web Server",
     "help": "Port the local web UI listens on (applies on next server start)."},
    {"key": "server_autostart", "label": "Start Server By Default", "type": "checkbox", "value_type": "bool",
     "help": "Launch the web server when running with no CLI arguments."},
    {"key": "server_open_browser", "label": "Open Browser On Start", "type": "checkbox", "value_type": "bool",
     "help": "Automatically open a browser when the server starts."},
]

# --- CONFIGURATION ---

def load_config(config_path):
    """Loads configuration from a YAML file."""
    print(f">> Loading configuration from {config_path}")
    with open(config_path, 'r', encoding='utf-8') as f:
        return yaml.safe_load(f)


def _coerce_field_value(field, value):
    """Coerces a raw form value to the type declared in the field schema."""
    value_type = field.get("value_type", "str")
    if value is None or (isinstance(value, str) and value.strip() == ""):
        return "" if value_type == "str" else None
    try:
        if value_type == "int":
            return int(value)
        if value_type == "float":
            return float(value)
        if value_type == "bool":
            return bool(value)
    except (ValueError, TypeError):
        return value
    return str(value)


def save_config(config_path, form_values):
    """Persists edited form values back to the YAML config file.

    Uses ruamel.yaml when available to preserve the file's comments and
    formatting, falling back to PyYAML (which drops comments) otherwise.
    """
    updates = {}
    for field in CONFIG_FIELDS:
        key = field["key"]
        if key in form_values:
            updates[key] = _coerce_field_value(field, form_values[key])

    try:
        from ruamel.yaml import YAML
        yaml_rt = YAML()
        yaml_rt.preserve_quotes = True
        with open(config_path, 'r', encoding='utf-8') as f:
            data = yaml_rt.load(f)
        for key, value in updates.items():
            data[key] = value
        with open(config_path, 'w', encoding='utf-8') as f:
            yaml_rt.dump(data, f)
    except ImportError:
        with open(config_path, 'r', encoding='utf-8') as f:
            data = yaml.safe_load(f) or {}
        data.update(updates)
        with open(config_path, 'w', encoding='utf-8') as f:
            yaml.safe_dump(data, f, sort_keys=False, allow_unicode=True)

    return updates


def get_all_models(api_url, base_filter=None, model_type="main", client=None):
    """Fetches all available models from InvokeAI, optionally filtered by base model."""
    print(f" -> Fetching models from InvokeAI API...")
    client = _client_or_default(client)
    try:
        params = {"model_type": model_type} if model_type else {}
        response = client.get(f"{api_url}/models/", params=params)
        
        if response.status_code != 200:
            print(f"{Fore.RED}❌ Failed to fetch models: "
                  f"{describe_http_failure(response.status_code)}{Style.RESET_ALL}")
            return []
        
        models = response.json().get('models', [])
        
        # Filter by base model if specified
        if base_filter:
            base_filter_lower = base_filter.lower()
            models = [m for m in models if (m.get('base') or m.get('base_model', '')).lower() == base_filter_lower]
        
        # Format model info
        model_list = []
        for m in models:
            model_info = {
                "key": m.get('key'),
                "hash": m.get('hash'),
                "name": m.get('name'),
                "base": (m.get('base') or m.get('base_model', 'unknown')).lower(),
                "type": (m.get('type') or m.get('model_type', 'main')).lower()
            }
            
            # Only include models with complete info
            if all(model_info.values()):
                model_list.append(model_info)
        
        print(f" ✅ Found {len(model_list)} models")
        if base_filter:
            print(f"    (filtered to base: {base_filter})")
        
        return model_list
    
    except Exception as e:
        print(f"{Fore.RED}❌ Error fetching models: {e}{Style.RESET_ALL}")
        traceback.print_exc()
        return []


def get_vae_info(target_name, api_url, client=None):
    """Fetches model info for a VAE by name from Invoke AI."""
    print(f" -> Looking up VAE info for: {target_name}")
    client = _client_or_default(client)
    try:
        response = client.get(f"{api_url}/models/", params={"model_type": "vae"})
        if response.status_code != 200:
            return None
        models = response.json().get('models', [])
        for m in models:
            if m.get('name') == target_name:
                vae_id = {
                    "key": m.get('key'),
                    "hash": m.get('hash'),
                    "name": m.get('name'),
                    "base": (m.get('base') or m.get('base_model', 'unknown')).lower(),
                    "type": "vae"
                }
                if vae_id['key']:
                    print(f" ✅ Found VAE: {target_name}")
                    return vae_id
        print(f"{Fore.YELLOW} ⚠️ VAE '{target_name}' not found — using model's bundled VAE.{Style.RESET_ALL}")
        return None
    except Exception as e:
        print(f"Error querying VAE models: {e}")
        return None


def queue_to_invoke(prompt, model_info, cfg_params, vae_info=None, on_error=None, client=None):
    """Submits a modular graph to Invoke AI to generate an image."""
    client = _client_or_default(client)
    seed = cfg_params.get('seed')
    if seed is None:
        seed = random.randint(0, 2**32 - 1)
    invoke_ai_api = cfg_params.get('invoke_ai_api')
    pos_prompt  = cfg_params.get('positive_prompt')
    neg_prompt  = cfg_params.get('negative_prompt')
    width       = cfg_params.get('width')
    height      = cfg_params.get('height')
    steps       = cfg_params.get('steps')
    cfg         = cfg_params.get('cfg_scale')
    scheduler   = cfg_params.get('scheduler')

    # Combine prompts
    final_prompt = prompt if pos_prompt is None else f"{prompt}, {pos_prompt}"

    nodes = {
        "loader": {"id": "loader", "type": "sdxl_model_loader", "model": model_info},
        "pos": {"id": "pos", "type": "sdxl_compel_prompt", "prompt": final_prompt, "style": final_prompt},
        "neg": {"id": "neg", "type": "sdxl_compel_prompt", "prompt": neg_prompt, "style": neg_prompt},
        "noise": {"id": "noise", "type": "noise", "width": width, "height": height, "seed": seed},
        "denoise": {"id": "denoise", "type": "denoise_latents", "steps": steps, "cfg_scale": cfg, "scheduler": scheduler},
        "metadata": {
            "id": "metadata",
            "type": "core_metadata",
            "positive_prompt": final_prompt,
            "negative_prompt": neg_prompt,
            "seed": seed,
            "width": width,
            "height": height,
            "steps": steps,
            "cfg_scale": cfg,
            "scheduler": scheduler,
            "model": model_info
        },
        "render": {"id": "render", "type": "l2i", "is_intermediate": False, "metadata": None}
    }

    # Add VAE loader if override is provided
    if vae_info:
        nodes["vae_loader"] = {"id": "vae_loader", "type": "vae_loader", "vae_model": vae_info}
        vae_source_node = "vae_loader"
    else:
        vae_source_node = "loader"

    graph = {
        "nodes": nodes,
        "edges": [
            # Connect Loader to Prompts (SDXL requires clip AND clip2)
            {"source": {"node_id": "loader", "field": "clip"}, "destination": {"node_id": "pos", "field": "clip"}},
            {"source": {"node_id": "loader", "field": "clip2"}, "destination": {"node_id": "pos", "field": "clip2"}},
            {"source": {"node_id": "loader", "field": "clip"}, "destination": {"node_id": "neg", "field": "clip"}},
            {"source": {"node_id": "loader", "field": "clip2"}, "destination": {"node_id": "neg", "field": "clip2"}},

            # Connect UNet and VAE
            {"source": {"node_id": "loader", "field": "unet"}, "destination": {"node_id": "denoise", "field": "unet"}},
            {"source": {"node_id": vae_source_node, "field": "vae"}, "destination": {"node_id": "render", "field": "vae"}},

            # Connect Conditionings
            {"source": {"node_id": "pos", "field": "conditioning"}, "destination": {"node_id": "denoise", "field": "positive_conditioning"}},
            {"source": {"node_id": "neg", "field": "conditioning"}, "destination": {"node_id": "denoise", "field": "negative_conditioning"}},

            # Connect Noise and Final Output
            {"source": {"node_id": "noise", "field": "noise"}, "destination": {"node_id": "denoise", "field": "noise"}},
            {"source": {"node_id": "denoise", "field": "latents"}, "destination": {"node_id": "render", "field": "latents"}},

            # Link metadata to render
            {"source": {"node_id": "metadata", "field": "metadata"}, "destination": {"node_id": "render", "field": "metadata"}}
        ]
    }

    payload = {"batch": {"graph": graph, "runs": 1}}
    
    try:
        res = client.post(f"{invoke_ai_api}/queue/default/enqueue_batch", json=payload)
        
        if res.status_code in [200, 201]:
            batch_id = res.json()['batch']['batch_id']
            print(f"{Fore.GREEN} 🚀 Job Enqueued! Batch: {batch_id}{Style.RESET_ALL}")
            return batch_id
        else:
            print(f"{Fore.RED}❌ Failed: {res.status_code} - {res.text}{Style.RESET_ALL}")
            error = {
                "stage": "enqueue", "status": "error",
                "http_status": res.status_code, "error_message": res.text,
            }
    except Exception as e:
        print(f"{Fore.RED}❌ Error queueing job: {e}{Style.RESET_ALL}")
        error = {
            "stage": "enqueue", "status": "error",
            "error_type": type(e).__name__, "error_message": str(e),
            "error_traceback": traceback.format_exc(),
        }
    if on_error:
        on_error(error)
    return None


def monitor_queue(batch_ids, api_url, batch_timeout=600, max_retries=3, on_error=None, client=None):
    """Polls the Invoke AI Queue API to track batch completion status with timing.
    
    Args:
        batch_ids: List of batch IDs to monitor
        api_url: InvokeAI API base URL
        batch_timeout: Maximum seconds to wait for a single batch (default: 600s/10min)
        max_retries: Maximum consecutive errors before skipping a batch (default: 3)
        on_error: Optional callback receiving batch ID and error details.
        client: Optional InvokeAIClient used for (authenticated) requests.
    
    Returns:
        dict: Mapping of batch_id to completion data (status, elapsed, completed, errors, canceled)
    """
    client = _client_or_default(client)
    pending_batches = {
        b_id: {
            "start_time": time.time(),
            "error_count": 0,
            "last_successful_check": time.time()
        } for b_id in batch_ids
    }
    completed_batches = {}  # Store results for return
    print(f"\n[Monitor] Tracking {len(pending_batches)} batches...")

    while pending_batches:
        current_time = time.time()
        
        for b_id in list(pending_batches.keys()):
            batch_data = pending_batches[b_id]
            elapsed = current_time - batch_data["start_time"]
            
            # Check for timeout
            if elapsed > batch_timeout:
                print(f"{Fore.YELLOW} ⚠️ Batch {b_id} timed out after {elapsed:.1f}s. Skipping.{Style.RESET_ALL}")
                completion_data = {
                    "end_time": current_time,
                    "elapsed": elapsed,
                    "status": "timeout",
                    "completed": 0,
                    "errors": 0,
                    "canceled": 1
                }
                completed_batches[b_id] = completion_data
                del pending_batches[b_id]
                if on_error:
                    on_error(b_id, {
                        "stage": "monitor", **completion_data,
                        "error_message": f"Batch exceeded timeout of {batch_timeout}s",
                    })
                continue
            
            url = f"{api_url}/queue/default/b/{b_id}/status"

            poll_error = None
            try:
                response = client.get(url, timeout=10)
                
                if response.status_code == 200:
                    # Reset error count on successful response
                    batch_data["error_count"] = 0
                    batch_data["last_successful_check"] = current_time
                    
                    data = response.json()
                    completed = data.get('completed', 0)
                    total     = data.get('total', 0)
                    errors    = data.get('errors', 0)
                    canceled  = data.get('canceled', 0)
                    in_progress = data.get('in_progress', 0)
                    pending = data.get('pending', 0)
                    waiting = data.get('waiting', 0)
                    failed = data.get('failed', 0)
                    
                    # Log unexpected conditions for debugging
                    accounted = completed + errors + canceled + failed
                    if accounted < total and (in_progress + pending + waiting == 0):
                        print(f"{Fore.CYAN} 🔍 Debug - Batch {b_id}: {completed}/{total} done, "
                              f"{errors} errors, {failed} failed, {canceled} canceled, "
                              f"{in_progress} in_progress, {pending} pending - "
                              f"Missing: {total - accounted} items{Style.RESET_ALL}")
                    
                    # Include 'failed' in the completion check
                    # Done when every item is accounted for
                    if completed + errors + canceled + failed >= total:
                        elapsed = current_time - batch_data["start_time"]
                        
                        # Combine errors and failed counts
                        total_errors = errors + failed
                        
                        # Determine actual status based on what happened
                        if canceled > 0 and completed == 0 and total_errors == 0:
                            status = "canceled"
                            status_icon = f"{Fore.YELLOW} ⚠️"
                        elif total_errors > 0 and completed == 0 and canceled == 0:
                            status = "failed"
                            status_icon = f"{Fore.RED} ❌"
                        elif canceled > 0 or total_errors > 0:
                            status = "completed_with_issues"
                            status_icon = f"{Fore.YELLOW} ⚠️"
                        else:
                            status = "completed"
                            status_icon = f"{Fore.GREEN} ✅"
                        
                        # Build detailed status message
                        status_parts = [f"{completed} success"]
                        if total_errors > 0:
                            status_parts.append(f"{total_errors} errors")
                        if canceled > 0:
                            status_parts.append(f"{canceled} canceled")
                        
                        print(f"{status_icon} Batch {b_id} finished in {elapsed:.1f}s "
                              f"({', '.join(status_parts)}).{Style.RESET_ALL}")
                        
                        # Store completion data (use combined error count)
                        completion_data = {
                            "end_time": current_time,
                            "elapsed": elapsed,
                            "completed": completed,
                            "errors": total_errors,
                            "canceled": canceled,
                            "status": status
                        }
                        completed_batches[b_id] = completion_data
                        del pending_batches[b_id]

                elif response.status_code == 404:
                    print(f"{Fore.YELLOW} ⚠️ Batch {b_id} not found (deleted or canceled). Skipping.{Style.RESET_ALL}")
                    completion_data = {
                        "end_time": current_time,
                        "elapsed": current_time - batch_data["start_time"],
                        "status": "not_found",
                        "completed": 0,
                        "errors": 0,
                        "canceled": 1
                    }
                    completed_batches[b_id] = completion_data
                    del pending_batches[b_id]

                else:
                    batch_data["error_count"] += 1
                    poll_error = {
                        "http_status": response.status_code,
                        "error_message": response.text,
                    }
                    print(f"{Fore.YELLOW} ⚠️ Could not get status for {b_id}: {response.status_code} "
                          f"(attempt {batch_data['error_count']}/{max_retries}){Style.RESET_ALL}")
                    
                    if batch_data["error_count"] >= max_retries:
                        print(f"{Fore.RED} ❌ Batch {b_id} exceeded max retries. Skipping.{Style.RESET_ALL}")
                        completion_data = {
                            "end_time": current_time,
                            "elapsed": current_time - batch_data["start_time"],
                            "status": "error",
                            "completed": 0,
                            "errors": 1,
                            "canceled": 0
                        }
                        completed_batches[b_id] = completion_data
                        del pending_batches[b_id]

            except requests.exceptions.Timeout as exc:
                batch_data["error_count"] += 1
                poll_error = {
                    "error_type": type(exc).__name__,
                    "error_message": str(exc) or "Queue status request timed out",
                }
                print(f"{Fore.YELLOW} ⚠️ Timeout checking batch {b_id} "
                      f"(attempt {batch_data['error_count']}/{max_retries}){Style.RESET_ALL}")
                
                if batch_data["error_count"] >= max_retries:
                    print(f"{Fore.RED} ❌ Batch {b_id} exceeded max retries. Skipping.{Style.RESET_ALL}")
                    completion_data = {
                        "end_time": current_time,
                        "elapsed": current_time - batch_data["start_time"],
                        "status": "timeout_error",
                        "completed": 0,
                        "errors": 1,
                        "canceled": 0
                    }
                    completed_batches[b_id] = completion_data
                    del pending_batches[b_id]
                    
            except Exception as e:
                batch_data["error_count"] += 1
                poll_error = {
                    "error_type": type(e).__name__, "error_message": str(e),
                    "error_traceback": traceback.format_exc(),
                }
                print(f"{Fore.RED} ❌ Connection error checking batch {b_id}: {e} "
                      f"(attempt {batch_data['error_count']}/{max_retries}){Style.RESET_ALL}")
                
                if batch_data["error_count"] >= max_retries:
                    print(f"{Fore.RED} ❌ Batch {b_id} exceeded max retries. Skipping.{Style.RESET_ALL}")
                    completion_data = {
                        "end_time": current_time,
                        "elapsed": current_time - batch_data["start_time"],
                        "status": "error",
                        "completed": 0,
                        "errors": 1,
                        "canceled": 0
                    }
                    completed_batches[b_id] = completion_data
                    del pending_batches[b_id]
            finally:
                result = completed_batches.get(b_id)
                if result and result.get("errors", 0) > 0 and result["status"] in (
                    "failed", "completed_with_issues"
                ):
                    result.update(get_batch_errors(b_id, api_url, client=client))
                if on_error and (
                    poll_error or (result and result["status"] != "completed")
                ):
                    details = {
                        "stage": "monitor",
                        "status": "retrying",
                        "error_message": f"Batch {b_id} monitoring failed",
                    }
                    if result:
                        details.update(result)
                        details["error_message"] = f"Batch ended with status: {result['status']}"
                    if poll_error:
                        details.update(poll_error)
                    on_error(b_id, details)

        if pending_batches:
            time.sleep(2)  # Poll every 2 seconds
    
    return completed_batches


def save_results(results, output_file):
    """Save benchmark results to a JSON file."""
    try:
        with open(output_file, 'w', encoding='utf-8') as f:
            json.dump(results, indent=2, fp=f)
        print(f"\n{Fore.CYAN}📊 Results saved to: {output_file}{Style.RESET_ALL}")
    except Exception as e:
        print(f"{Fore.RED}❌ Error saving results: {e}{Style.RESET_ALL}")


def execute_benchmark(config, output_file=None):
    """Runs the full benchmark workflow for an already-resolved config dict.

    Shared entry point used by both the CLI and the web server so the two
    surfaces always exercise identical behaviour.
    """
    # Use prompt from config (CLI/web overrides are applied before this call)
    prompt = config.get('default_prompt')
    if not prompt:
        print(f"{Fore.RED}❌ No prompt provided. Set default_prompt in config.yaml or pass --prompt.{Style.RESET_ALL}")
        return

    invoke_ai_api   = config.get('invoke_ai_api')
    invoke_ai_api_v2 = config.get('invoke_ai_api_v2')
    
    cfg_params = {
        'invoke_ai_api': invoke_ai_api,
        'negative_prompt': config.get('negative_prompt'),
        'positive_prompt': config.get('positive_prompt'),
        'width':           config.get('width'),
        'height':          config.get('height'),
        'steps':           config.get('steps'),
        'cfg_scale':       config.get('cfg_scale'),
        'scheduler':       config.get('scheduler'),
        'seed':            config.get('seed'),  # Use fixed seed for consistent benchmarking
    }

    # Resolve selection parameters from config (overrides already merged in)
    base_filter = config.get('base_filter')
    max_models = config.get('max_models')
    use_all_models = config.get('use_all_models', False)
    randomize_models = config.get('randomize_models', True)
    iterations = config.get('iterations', 1)

    # Fetch all available models
    client = InvokeAIClient.from_config(config)
    all_models = get_all_models(
        invoke_ai_api_v2, base_filter=base_filter, model_type="main", client=client
    )
    
    if not all_models:
        print(f"{Fore.RED}❌ No models found. Check your InvokeAI connection.{Style.RESET_ALL}")
        return

    if use_all_models:
        print(f" -> Using all {len(all_models)} matching models")
    else:
        if randomize_models:
            random.shuffle(all_models)
            print(f" -> Models randomized for selection")
        if max_models and max_models > 0:
            all_models = all_models[:max_models]
            print(f" -> Limited to {len(all_models)} models")

    # Look up VAE override (if configured)
    vae_override_name = config.get('vae_override', '').strip()
    vae_info = None
    if vae_override_name:
        vae_info = get_vae_info(vae_override_name, invoke_ai_api_v2, client=client)

    # Display benchmark configuration
    print(f"\n{Fore.CYAN}{'='*60}{Style.RESET_ALL}")
    print(f"{Fore.CYAN}BENCHMARK CONFIGURATION{Style.RESET_ALL}")
    print(f"{Fore.CYAN}{'='*60}{Style.RESET_ALL}")
    print(f"Prompt: {prompt}")
    print(f"Models: {len(all_models)}")
    print(f"Iterations per model: {iterations}")
    print(f"Image size: {cfg_params['width']}x{cfg_params['height']}")
    print(f"Steps: {cfg_params['steps']}")
    print(f"CFG Scale: {cfg_params['cfg_scale']}")
    print(f"Scheduler: {cfg_params['scheduler']}")
    if cfg_params.get('seed'):
        print(f"Seed: {cfg_params['seed']} (fixed)")
    print(f"{Fore.CYAN}{'='*60}{Style.RESET_ALL}\n")

    # Queue jobs for each model
    benchmark_start = time.time()
    batch_info = []
    error_log = ModelErrorLog(MODEL_ERRORS_FILE)
    run_id = datetime.now().astimezone().isoformat()
    
    for idx, model_info in enumerate(all_models, 1):
        model_name = model_info['name']
        print(f"\n{Fore.BLUE}[{idx}/{len(all_models)}] Queuing: {model_name}{Style.RESET_ALL}")
        
        for iteration in range(iterations):
            context = {
                "run_id": run_id,
                "model_name": model_name,
                "model_key": model_info['key'],
                "model_base": model_info['base'],
                "iteration": iteration + 1,
                "batch_id": None,
            }
            batch_id = queue_to_invoke(
                prompt, model_info, cfg_params, vae_info,
                on_error=lambda details, context=context: error_log.record(context, details),
                client=client,
            )
            if batch_id:
                batch_info.append({
                    "batch_id": batch_id,
                    "model_name": model_name,
                    "model_key": model_info['key'],
                    "model_base": model_info['base'],
                    "iteration": iteration + 1,
                    "queue_time": time.time()
                })
            time.sleep(0.5)  # Small delay between queue operations

    if not batch_info:
        print(f"{Fore.RED}❌ No jobs were queued successfully.{Style.RESET_ALL}")
        return

    # Monitor all batches
    print(f"\n{Fore.CYAN}Monitoring {len(batch_info)} jobs across {len(all_models)} models...{Style.RESET_ALL}")
    print(f"{Fore.CYAN}Press Ctrl+C to stop monitoring (jobs will continue in InvokeAI){Style.RESET_ALL}")
    batch_ids = [b["batch_id"] for b in batch_info]
    
    # Get timeout configuration from config (default 600s = 10 minutes)
    batch_timeout = config.get('batch_timeout', 600)
    max_retries = config.get('max_retries', 3)

    batches_by_id = {batch["batch_id"]: batch for batch in batch_info}

    def record_batch_error(batch_id, details):
        error_log.record(
            {"run_id": run_id, **batches_by_id[batch_id]}, details
        )
    
    try:
        batch_results = monitor_queue(
            batch_ids, invoke_ai_api, batch_timeout=batch_timeout,
            max_retries=max_retries, on_error=record_batch_error, client=client,
        )
    except KeyboardInterrupt:
        print(f"\n{Fore.YELLOW}⚠️ Monitoring interrupted by user. Jobs will continue in InvokeAI.{Style.RESET_ALL}")
        print(f"{Fore.YELLOW}You can check their status in the InvokeAI queue panel.{Style.RESET_ALL}")
        batch_results = {}
    
    # Merge batch results back into batch_info
    for batch in batch_info:
        batch_id = batch["batch_id"]
        if batch_id in batch_results:
            batch.update(batch_results[batch_id])
    
    benchmark_end = time.time()
    total_time = benchmark_end - benchmark_start

    # Calculate summary statistics
    status_counts = {}
    total_completed = 0
    total_errors = 0
    total_canceled = 0
    
    for batch in batch_info:
        status = batch.get('status', 'unknown')
        status_counts[status] = status_counts.get(status, 0) + 1
        total_completed += batch.get('completed', 0)
        total_errors += batch.get('errors', 0)
        total_canceled += batch.get('canceled', 0)

    # Compile results
    results = {
        "benchmark_date": datetime.now().isoformat(),
        "prompt": prompt,
        "config": {
            "width": cfg_params['width'],
            "height": cfg_params['height'],
            "steps": cfg_params['steps'],
            "cfg_scale": cfg_params['cfg_scale'],
            "scheduler": cfg_params['scheduler'],
            "seed": cfg_params.get('seed'),
            "base_filter": base_filter,
            "max_models": max_models,
            "use_all_models": use_all_models,
            "randomize_models": randomize_models,
            "iterations": iterations
        },
        "total_models": len(all_models),
        "total_iterations": len(batch_info),
        "total_time_seconds": total_time,
        "summary": {
            "total_completed": total_completed,
            "total_errors": total_errors,
            "total_canceled": total_canceled,
            "status_counts": status_counts
        },
        "batches": batch_info
    }

    # Generate output filename
    if output_file:
        pass
    else:
        # Use logs_path from config
        logs_path = config.get('logs_path', './logs')
        # Make path absolute if it's relative
        if not os.path.isabs(logs_path):
            logs_path = os.path.join(os.path.dirname(__file__), logs_path)
        # Create logs directory if it doesn't exist
        os.makedirs(logs_path, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        output_file = os.path.join(logs_path, f"benchmark_{timestamp}.json")

    save_results(results, output_file)

    # Summary
    print(f"\n{Fore.GREEN}{'='*60}{Style.RESET_ALL}")
    print(f"{Fore.GREEN}BENCHMARK COMPLETE{Style.RESET_ALL}")
    print(f"{Fore.GREEN}{'='*60}{Style.RESET_ALL}")
    print(f"Total Models: {len(all_models)}")
    print(f"Total Jobs: {len(batch_info)}")
    print(f"Total Time: {total_time:.1f}s ({total_time/60:.1f} minutes)")
    print(f"Average per model: {total_time/len(all_models):.1f}s")
    print(f"\nJob Status:")
    print(f"  Completed: {status_counts.get('completed', 0)}")
    if status_counts.get('completed_with_issues', 0) > 0:
        print(f"  Completed with issues: {status_counts.get('completed_with_issues', 0)}")
    if total_canceled > 0:
        print(f"  Canceled: {status_counts.get('canceled', 0)} ({total_canceled} items)")
    if total_errors > 0:
        print(f"  Failed: {status_counts.get('failed', 0)} ({total_errors} items)")
    if status_counts.get('timeout', 0) > 0:
        print(f"  Timed out: {status_counts.get('timeout', 0)}")
    if status_counts.get('error', 0) > 0 or status_counts.get('timeout_error', 0) > 0:
        print(f"  Errors: {status_counts.get('error', 0) + status_counts.get('timeout_error', 0)}")
    if status_counts.get('not_found', 0) > 0:
        print(f"  Not found: {status_counts.get('not_found', 0)}")
    print(f"{Fore.GREEN}{'='*60}{Style.RESET_ALL}")

    # Desktop notification
    notification.notify(
        title="InvokeAI Benchmark Complete",
        message=f"Tested {len(all_models)} models in {total_time/60:.1f} minutes",
        app_name="InvokeAI Benchmark",
        timeout=10
    )

    return results


# --- WEB SERVER MODE ---

_ANSI_RE = re.compile(r'\x1b\[[0-9;]*m')


def _strip_ansi(text):
    """Removes ANSI colour escape codes so log text is readable in the browser."""
    return _ANSI_RE.sub('', text)


class RunStatus:
    """Thread-safe holder for the live state and log output of a benchmark run."""

    def __init__(self):
        self._lock = threading.Lock()
        self.state = "idle"  # idle | running | completed | error
        self.lines = []
        self._partial = ""
        self.started_at = None
        self.finished_at = None
        self.error = None

    def start(self):
        with self._lock:
            self.state = "running"
            self.lines = []
            self._partial = ""
            self.started_at = time.time()
            self.finished_at = None
            self.error = None

    def append_output(self, text):
        """Buffers raw stdout text and splits it into clean log lines."""
        with self._lock:
            self._partial += text
            while "\n" in self._partial:
                line, self._partial = self._partial.split("\n", 1)
                self.lines.append(_strip_ansi(line))

    def finish(self, error=None):
        with self._lock:
            if self._partial:
                self.lines.append(_strip_ansi(self._partial))
                self._partial = ""
            self.state = "error" if error else "completed"
            self.error = error
            self.finished_at = time.time()

    def snapshot(self, since=0):
        with self._lock:
            return {
                "state": self.state,
                "lines": self.lines[since:],
                "total_lines": len(self.lines),
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "elapsed": (self.finished_at or time.time()) - self.started_at if self.started_at else 0,
                "error": self.error,
            }


class _TeeStream:
    """Writes stdout to both the real console and a RunStatus log buffer."""

    def __init__(self, original, status):
        self._original = original
        self._status = status

    def write(self, text):
        self._original.write(text)
        self._status.append_output(text)

    def flush(self):
        self._original.flush()


class BrainstormServer:
    """Coordinates the web UI: config persistence and single benchmark runs."""

    def __init__(self, config_file, host, port):
        self.config_file = config_file
        self.host = host
        self.port = port
        self.status = RunStatus()
        self._run_lock = threading.Lock()
        self._thread = None

    def is_running(self):
        return self.status.state == "running"

    def start_run(self):
        """Starts a benchmark in a background thread. Returns False if one is active."""
        with self._run_lock:
            if self.is_running():
                return False
            self.status.start()
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()
            return True

    def _run(self):
        old_stdout = sys.stdout
        sys.stdout = _TeeStream(old_stdout, self.status)
        error = None
        try:
            config = load_config(self.config_file)
            execute_benchmark(config)
        except Exception as exc:
            traceback.print_exc()
            error = str(exc)
        finally:
            sys.stdout = old_stdout
            self.status.finish(error=error)




def _make_handler(server):
    """Builds an HTTP request handler bound to a BrainstormServer instance."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # Silence default per-request console logging

        def _send_json(self, payload, status=200):
            body = json.dumps(payload).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self):
            length = int(self.headers.get('Content-Length', 0))
            if not length:
                return {}
            raw = self.rfile.read(length)
            return json.loads(raw.decode('utf-8'))

        def do_GET(self):
            route = urlparse(self.path)
            if route.path == '/':
                with open(PAGE_TEMPLATE_FILE, 'r', encoding='utf-8') as template_file:
                    body = template_file.read().encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif route.path == '/api/schema':
                self._send_json(CONFIG_FIELDS)
            elif route.path == '/api/config':
                self._send_json(load_config(server.config_file))
            elif route.path == '/api/status':
                since = int(parse_qs(route.query).get('since', [0])[0])
                self._send_json(server.status.snapshot(since=since))
            else:
                self._send_json({"error": "not found"}, status=404)

        def do_POST(self):
            route = urlparse(self.path)
            try:
                data = self._read_json()
            except (ValueError, json.JSONDecodeError):
                self._send_json({"error": "invalid JSON body"}, status=400)
                return

            if route.path == '/api/config':
                save_config(server.config_file, data)
                self._send_json({"ok": True})
            elif route.path == '/api/run':
                save_config(server.config_file, data)
                if server.start_run():
                    self._send_json({"ok": True, "started": True})
                else:
                    self._send_json({"error": "A benchmark is already running"}, status=409)
            else:
                self._send_json({"error": "not found"}, status=404)

    return Handler


def run_server(config_file, host="127.0.0.1", port=7865, open_browser=True):
    """Starts the local web UI server for editing config and running benchmarks."""
    server = BrainstormServer(config_file, host, port)
    httpd = ThreadingHTTPServer((host, port), _make_handler(server))
    url = f"http://{host}:{port}"
    print(f"\n{Fore.CYAN}{'='*60}{Style.RESET_ALL}")
    print(f"{Fore.CYAN}Brainstorm InvokeAI web server running{Style.RESET_ALL}")
    print(f"{Fore.CYAN}{'='*60}{Style.RESET_ALL}")
    print(f"  URL:    {Fore.GREEN}{url}{Style.RESET_ALL}")
    print(f"  Config: {config_file}")
    print(f"  Press Ctrl+C to stop.\n")
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print(f"\n{Fore.YELLOW}Server stopped.{Style.RESET_ALL}")
    finally:
        httpd.server_close()


def main():
    """Parses CLI arguments and dispatches to CLI benchmark or web server mode."""
    parser = argparse.ArgumentParser(description="Benchmark InvokeAI models with a test prompt")
    parser.add_argument(
        "--server",
        action="store_true",
        help="Launch the web UI to edit config and run benchmarks from the browser"
    )
    parser.add_argument("--host", type=str, default="127.0.0.1", help="Host for --server mode")
    parser.add_argument("--port", type=int, default=None, help="Port for --server mode (overrides server_port in config)")
    parser.add_argument(
        "--prompt",
        type=str,
        default=None,
        help="Text prompt to use for benchmarking (uses default_prompt from config if not specified)"
    )
    parser.add_argument(
        "--max-models",
        type=int,
        default=None,
        help="Maximum number of models to benchmark (default: all models)"
    )
    parser.add_argument(
        "--base-filter",
        type=str,
        default=None,
        help="Filter models by base type (e.g., 'sdxl', 'sd-1', 'sd-2')"
    )
    parser.add_argument(
        "--iterations",
        type=int,
        default=None,
        help="Number of iterations per model (default: from config or 1)"
    )
    parser.add_argument(
        "--output",
        type=str,
        default=None,
        help="Output file for benchmark results (default: benchmark_TIMESTAMP.json)"
    )

    args = parser.parse_args()

    load_env_file(ENV_FILE)

    # Load configuration and merge CLI overrides before running the benchmark
    config = load_config(CONFIG_FILE)

    # Autostart applies only when no benchmark-specific CLI arguments were given
    no_benchmark_args = not any([
        args.prompt, args.max_models is not None, args.base_filter,
        args.iterations is not None, args.output
    ])
    start_server = args.server or (config.get('server_autostart', False) and no_benchmark_args)

    if start_server:
        port = args.port if args.port is not None else config.get('server_port', 7865)
        open_browser = config.get('server_open_browser', True)
        run_server(CONFIG_FILE, host=args.host, port=port, open_browser=open_browser)
        return

    if args.prompt:
        config['default_prompt'] = args.prompt
    if args.max_models is not None:
        config['max_models'] = args.max_models
    if args.base_filter:
        config['base_filter'] = args.base_filter
    if args.iterations is not None:
        config['iterations'] = args.iterations

    execute_benchmark(config, output_file=args.output)


if __name__ == "__main__":
    main()
