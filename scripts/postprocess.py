#!/usr/bin/env python3
"""
postprocess.py — Transform kompose scaffolding into a proper Helm chart.

Reads raw kompose YAML output from .tmp-chart/templates/,
applies transformations, and writes the final chart to charts/any-sync/.

Transformations:
  1. Exclude migration/legacy/build-only services (s3-guard, minio-legacy, s3-migrate, minio, create-bucket, any-sync-init)
  2. Skip hand-crafted services provided by helm-templates/ (garage, netcheck)
  3. Deployment → StatefulSet for mongo-1, redis (with volumeClaimTemplates + optional storageClassName)
  4. Pod → Job for any-sync-coordinator-bootstrap (with Helm hook annotations + Secret mounts)
  5. Hardcoded values → {{ .Values.* }} Helm template references (unquoted ints for ports)
  6. Annotation/label/selector cleanup (app.kubernetes.io/* on Deployments, StatefulSets, Jobs, Services)
  7. RFC 1123 lowercase Service port names
  8. MongoDB FQDN single /bin/sh -c livenessProbe with relaxed timeouts
  9. Generate values.yaml (v8.0.1 / Garage) and Chart.yaml (0.2.0 / 8.0.1)
"""

import os
import sys
import copy
import glob
import re
import yaml


# ---------------------------------------------------------------------------
# Configuration: which services get which treatment
# ---------------------------------------------------------------------------

STATEFULSET_SERVICES = {"mongo-1", "redis"}

JOB_SERVICES = {
    "any-sync-init": {
        "hook": "pre-install,pre-upgrade",
        "hook_weight": "-5",
        "hook_delete_policy": "before-hook-creation",
    },
    "any-sync-coordinator-bootstrap": {
        "hook": "post-install,post-upgrade",
        "hook_weight": "1",
        "hook_delete_policy": "before-hook-creation",
    },
}

# Services completely excluded from generated templates
EXCLUDE_SERVICES = {
    "s3-guard",
    "minio-legacy",
    "s3-migrate",
    "minio",
    "create-bucket",
    "any-sync-init",
}

# Services provided as hand-crafted templates in helm-templates/
HAND_CRAFTED_SERVICES = {"garage", "netcheck"}

# Services that should NOT have a Service resource generated
NO_SERVICE = {"netcheck", "any-sync-init", "any-sync-coordinator-bootstrap", "garage"}

# Maps kompose service names to values.yaml keys
SERVICE_VALUE_KEYS = {
    "mongo-1": "mongo",
    "redis": "redis",
    "garage": "garage",
    "any-sync-coordinator": "coordinator",
    "any-sync-filenode": "filenode",
    "any-sync-node-1": "syncNode1",
    "any-sync-node-2": "syncNode2",
    "any-sync-node-3": "syncNode3",
    "any-sync-consensusnode": "consensusnode",
    "netcheck": "netcheck",
    "any-sync-init": "init",
    "any-sync-coordinator-bootstrap": "coordinatorBootstrap",
}

# Image defaults pinned to upstream v8.0.1 .env.example (+ cluster 7.0.45 / 7.2.0-v20 patches)
IMAGE_DEFAULTS = {
    "mongo": {"repository": "mongo", "tag": "7.0.45"},
    "redis": {"repository": "redis/redis-stack-server", "tag": "7.2.0-v20"},
    "garage": {"repository": "dxflrs/garage", "tag": "v2.3.0"},
    "coordinator": {"repository": "ghcr.io/anyproto/any-sync-coordinator", "tag": "v0.13.0"},
    "filenode": {"repository": "ghcr.io/anyproto/any-sync-filenode", "tag": "v0.13.0"},
    "syncNode1": {"repository": "ghcr.io/anyproto/any-sync-node", "tag": "v0.13.1"},
    "syncNode2": {"repository": "ghcr.io/anyproto/any-sync-node", "tag": "v0.13.1"},
    "syncNode3": {"repository": "ghcr.io/anyproto/any-sync-node", "tag": "v0.13.1"},
    "consensusnode": {"repository": "ghcr.io/anyproto/any-sync-consensusnode", "tag": "v0.13.0"},
    "netcheck": {"repository": "ghcr.io/anyproto/any-sync-tools", "tag": "latest"},
    "init": {"repository": "ghcr.io/anyproto/any-sync-tools", "tag": "latest"},
    "coordinatorBootstrap": {"repository": "ghcr.io/anyproto/any-sync-coordinator", "tag": "v0.13.0"},
}


# ---------------------------------------------------------------------------
# YAML helpers
# ---------------------------------------------------------------------------

class PlainScalar(str):
    """String rendered unquoted so Helm template expressions evaluate to ints."""
    pass


def plain_scalar_representer(dumper, data):
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style="")


yaml.add_representer(PlainScalar, plain_scalar_representer)


def load_yaml(path):
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def dump_yaml(data, path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    text = yaml.dump(data, default_flow_style=False, sort_keys=False, width=4096)
    # PyYAML quotes plain scalars starting with '{'; unquote integer port template refs
    text = re.sub(
        r"(?m)^(\s*(?:-\s*)?(?:containerPort|port|targetPort|nodePort):\s*)'(\{\{\s*\.Values\.[\w.]+\s*\}\})'$",
        r"\1\2",
        text,
    )
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def load_all_yamls(directory):
    """Load all YAML files from a directory, returning list of (filename, data)."""
    results = []
    for filepath in sorted(glob.glob(os.path.join(directory, "*.yaml"))):
        data = load_yaml(filepath)
        if data:
            results.append((os.path.basename(filepath), data))
    return results


def inject_storage_class_template(path, value_key):
    """Insert conditional storageClassName into StatefulSet volumeClaimTemplates."""
    with open(path, "r", encoding="utf-8") as f:
        content = f.read()
    vct_marker = "volumeClaimTemplates:\n"
    if vct_marker not in content or "storageClassName:" in content:
        return
    head, tail = content.split(vct_marker, 1)
    m = re.search(r"(?m)^( +)resources:\n", tail)
    if not m:
        return
    indent = m.group(1)
    snippet = (
        f"{indent}{{{{- if .Values.{value_key}.persistence.storageClass }}}}\n"
        f"{indent}storageClassName: {{{{ .Values.{value_key}.persistence.storageClass | quote }}}}\n"
        f"{indent}{{{{- end }}}}\n"
    )
    tail = tail[: m.start()] + snippet + tail[m.start() :]
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(head + vct_marker + tail)


# ---------------------------------------------------------------------------
# Service name extraction
# ---------------------------------------------------------------------------

def get_service_name(data):
    """Extract the service name from kompose labels."""
    labels = data.get("metadata", {}).get("labels", {})
    return labels.get("io.kompose.service", "")


def get_value_key(service_name):
    """Map a service name to its values.yaml key."""
    return SERVICE_VALUE_KEYS.get(service_name, service_name.replace("-", "_"))


# ---------------------------------------------------------------------------
# Cleanup
# ---------------------------------------------------------------------------

def clean_annotations(data):
    """Remove kompose-specific annotations from metadata and pod template."""
    for loc in [data, data.get("spec", {}).get("template", {})]:
        annotations = loc.get("metadata", {}).get("annotations", {})
        for key in list(annotations.keys()):
            if key.startswith("kompose."):
                del annotations[key]
        if not annotations and "annotations" in loc.get("metadata", {}):
            del loc["metadata"]["annotations"]


def clean_labels(data):
    """Replace io.kompose.service labels and selectors with app.kubernetes.io labels."""
    service_name = get_service_name(data)
    if not service_name:
        return

    for loc in [data, data.get("spec", {}).get("template", {})]:
        if not loc:
            continue
        metadata = loc.get("metadata", {})
        if not metadata:
            continue
        labels = metadata.get("labels", {})
        if "io.kompose.service" in labels:
            del labels["io.kompose.service"]
        labels["app.kubernetes.io/name"] = service_name
        labels["app.kubernetes.io/instance"] = "{{ .Release.Name }}"
        labels["app.kubernetes.io/managed-by"] = "{{ .Release.Service }}"

    spec = data.get("spec", {})
    selector = spec.get("selector", {})

    # Workload selector.matchLabels (Deployment / StatefulSet)
    match_labels = selector.get("matchLabels", {})
    if "io.kompose.service" in match_labels:
        del match_labels["io.kompose.service"]
        match_labels["app.kubernetes.io/name"] = service_name
        match_labels["app.kubernetes.io/instance"] = "{{ .Release.Name }}"

    # Service spec.selector
    if data.get("kind") == "Service" and "io.kompose.service" in selector:
        del selector["io.kompose.service"]
        selector["app.kubernetes.io/name"] = service_name
        selector["app.kubernetes.io/instance"] = "{{ .Release.Name }}"


# ---------------------------------------------------------------------------
# Image templating
# ---------------------------------------------------------------------------

def templatize_image(data, value_key):
    """Replace hardcoded image with {{ .Values }} reference."""
    containers = (
        data.get("spec", {})
        .get("template", {})
        .get("spec", {})
        .get("containers", [])
    )
    if not containers:
        containers = data.get("spec", {}).get("containers", [])

    for container in containers:
        if "image" in container:
            container["image"] = (
                f"{{{{ .Values.{value_key}.image.repository }}}}:"
                f"{{{{ .Values.{value_key}.image.tag }}}}"
            )


# ---------------------------------------------------------------------------
# Resource limit templating
# ---------------------------------------------------------------------------

def templatize_resources(data, value_key):
    """Replace hardcoded resource limits with {{ .Values }} references."""
    containers = (
        data.get("spec", {})
        .get("template", {})
        .get("spec", {})
        .get("containers", [])
    )
    for container in containers:
        resources = container.get("resources", {})
        limits = resources.get("limits", {})
        if "memory" in limits:
            limits["memory"] = f"{{{{ .Values.{value_key}.resources.limits.memory }}}}"
            if "requests" not in resources:
                resources["requests"] = {}
            resources["requests"]["memory"] = f"{{{{ .Values.{value_key}.resources.requests.memory }}}}"
            container["resources"] = resources


# ---------------------------------------------------------------------------
# Secret config mounts
# ---------------------------------------------------------------------------

def templatize_secret_mounts(data, service_name):
    """Replace PVC mounts for config and AWS credentials with K8s Secret mounts.

    Supports both Deployments (spec.template.spec) and bare Pods (spec).
    """
    config_mapping = {
        "any-sync-node-1": "node-1.yml",
        "any-sync-node-2": "node-2.yml",
        "any-sync-node-3": "node-3.yml",
        "any-sync-coordinator": "coordinator.yml",
        "any-sync-coordinator-bootstrap": "coordinator.yml",
        "any-sync-filenode": "filenode.yml",
        "any-sync-consensusnode": "consensusnode.yml",
    }
    if service_name not in config_mapping:
        return

    config_key = config_mapping[service_name]

    if "template" in data.get("spec", {}):
        pod_spec = data["spec"]["template"].setdefault("spec", {})
    else:
        pod_spec = data.setdefault("spec", {})

    containers = pod_spec.get("containers", [])
    for container in containers:
        new_mounts = []
        for mount in container.get("volumeMounts", []):
            mount_path = mount.get("mountPath", "")
            if mount_path.startswith("/etc/any-sync-"):
                mount["name"] = "network-configs"
                mount["subPath"] = config_key
                mount["mountPath"] = mount_path + "/config.yml"
                new_mounts.append(mount)
                if service_name in ("any-sync-coordinator", "any-sync-coordinator-bootstrap"):
                    new_mounts.append({
                        "name": "network-configs",
                        "mountPath": "/etc/any-sync-coordinator/network.yml",
                        "subPath": "network.yml",
                    })
            elif mount_path == "/root/.aws":
                mount["name"] = "network-configs"
                mount["subPath"] = "aws-credentials"
                mount["mountPath"] = "/root/.aws/credentials"
                new_mounts.append(mount)
            else:
                new_mounts.append(mount)
        container["volumeMounts"] = new_mounts

    volumes = pod_spec.get("volumes", [])
    referenced_volumes = {
        mount["name"]
        for container in containers
        for mount in container.get("volumeMounts", [])
    }

    new_volumes = [
        vol for vol in volumes
        if vol.get("name") in referenced_volumes and vol.get("name") != "network-configs"
    ]

    if "network-configs" in referenced_volumes:
        new_volumes.append({
            "name": "network-configs",
            "secret": {
                "secretName": '{{ include "any-sync.fullname" . }}-network-configs'
            },
        })

    pod_spec["volumes"] = new_volumes


# ---------------------------------------------------------------------------
# Port and probe templating
# ---------------------------------------------------------------------------

PORT_DEFAULTS = {
    "mongo": 27001,
    "redis": 6379,
    "garage": 3900,
    "coordinator": 1004,
    "filenode": 1005,
    "syncNode1": 1001,
    "syncNode2": 1002,
    "syncNode3": 1003,
    "consensusnode": 1006,
}

QUIC_PORT_DEFAULTS = {
    "coordinator": 1014,
    "filenode": 1015,
    "syncNode1": 1011,
    "syncNode2": 1012,
    "syncNode3": 1013,
    "consensusnode": 1016,
}

# Services exposed externally via NodePort
EXTERNAL_SERVICES = {
    "syncNode1", "syncNode2", "syncNode3",
    "coordinator", "filenode", "consensusnode",
}


def templatize_ports(data, value_key):
    """Replace hardcoded port numbers in container specs with {{ .Values }} references."""
    if value_key not in PORT_DEFAULTS:
        return

    default_port = PORT_DEFAULTS[value_key]
    port_str_ref = f"{{{{ .Values.{value_key}.port }}}}"
    port_int_ref = PlainScalar(port_str_ref)

    containers = (
        data.get("spec", {})
        .get("template", {})
        .get("spec", {})
        .get("containers", [])
    )
    for container in containers:
        # Container ports (unquoted integers after Helm renders)
        for port_entry in container.get("ports", []):
            if port_entry.get("containerPort") == default_port:
                port_entry["containerPort"] = port_int_ref
            if value_key in QUIC_PORT_DEFAULTS:
                quic_default = QUIC_PORT_DEFAULTS[value_key]
                if port_entry.get("containerPort") == quic_default:
                    port_entry["containerPort"] = PlainScalar(
                        f"{{{{ .Values.{value_key}.quicPort }}}}"
                    )

        # Command args (strings)
        args = container.get("args", [])
        for i, arg in enumerate(args):
            if arg == str(default_port):
                args[i] = port_str_ref

        # Mongo-specific: replica set arg + single /bin/sh -c FQDN livenessProbe
        if value_key == "mongo":
            for arg_idx, arg in enumerate(args):
                if arg == "rs0":
                    args[arg_idx] = "{{ .Values.mongo.replicaSet }}"

            container["livenessProbe"] = {
                "exec": {
                    "command": [
                        "/bin/sh",
                        "-c",
                        (
                            'mongosh --port {{ .Values.mongo.port }} --quiet --eval '
                            '"try {rs.initiate({_id:\'{{ .Values.mongo.replicaSet }}\','
                            'members:[{_id:0,host:\\"mongo-1-0.mongo-1.'
                            '{{ .Release.Namespace }}.svc.cluster.local:'
                            '{{ .Values.mongo.port }}\\"}]})} catch(e) {}; '
                            'db.adminCommand(\'ping\')"'
                        ),
                    ]
                },
                "initialDelaySeconds": 60,
                "periodSeconds": 15,
                "timeoutSeconds": 30,
                "failureThreshold": 6,
            }

        # Redis-specific: templatize --maxmemory and livenessProbe port
        if value_key == "redis":
            for i, arg in enumerate(args):
                if arg == "--maxmemory" and i + 1 < len(args):
                    args[i + 1] = "{{ .Values.redis.maxMemory }}"
            probe_cmd = container.get("livenessProbe", {}).get("exec", {}).get("command", [])
            for i, token in enumerate(probe_cmd):
                if token == str(default_port):
                    probe_cmd[i] = port_str_ref


def templatize_service_ports(data, value_key):
    """Replace hardcoded port numbers in Service specs with unquoted {{ .Values }} refs.

    For externally-exposed any-sync services, also:
    - Set type: NodePort
    - Add nodePort fields
    - Templatize QUIC ports
    - Lowercase port names for RFC 1123 compliance
    """
    if value_key not in PORT_DEFAULTS:
        return

    default_port = PORT_DEFAULTS[value_key]
    port_int_ref = PlainScalar(f"{{{{ .Values.{value_key}.port }}}}")
    is_external = value_key in EXTERNAL_SERVICES

    if is_external:
        data["spec"]["type"] = "NodePort"

    for port_entry in data.get("spec", {}).get("ports", []):
        # TCP port
        if port_entry.get("port") == default_port or port_entry.get("name") == str(default_port):
            port_entry["name"] = f"{value_key}-tcp".lower()
            port_entry["port"] = port_int_ref
            port_entry["targetPort"] = port_int_ref
            if is_external:
                port_entry["nodePort"] = PlainScalar(f"{{{{ .Values.{value_key}.nodePort }}}}")
        elif port_entry.get("targetPort") == default_port:
            port_entry["targetPort"] = port_int_ref
            if port_entry.get("port") == default_port:
                port_entry["port"] = port_int_ref

        # QUIC port
        if value_key in QUIC_PORT_DEFAULTS:
            quic_default = QUIC_PORT_DEFAULTS[value_key]
            if port_entry.get("port") == quic_default or port_entry.get("name") == str(quic_default):
                quic_int_ref = PlainScalar(f"{{{{ .Values.{value_key}.quicPort }}}}")
                port_entry["name"] = f"{value_key}-quic".lower()
                port_entry["port"] = quic_int_ref
                port_entry["targetPort"] = quic_int_ref
                if is_external:
                    port_entry["nodePort"] = PlainScalar(
                        f"{{{{ .Values.{value_key}.quicNodePort }}}}"
                    )


# ---------------------------------------------------------------------------
# Deployment → StatefulSet
# ---------------------------------------------------------------------------

def convert_to_statefulset(deployment, pvc_files, service_name, value_key):
    """Convert a Deployment to a StatefulSet with volumeClaimTemplates."""
    deployment["kind"] = "StatefulSet"
    deployment["apiVersion"] = "apps/v1"

    spec = deployment["spec"]
    spec["serviceName"] = service_name
    spec.pop("strategy", None)

    volume_claim_templates = []
    volumes = spec.get("template", {}).get("spec", {}).get("volumes", [])
    remaining_volumes = []

    for vol in volumes:
        pvc_ref = vol.get("persistentVolumeClaim", {}).get("claimName", "")
        if pvc_ref and pvc_ref in pvc_files:
            pvc_data = pvc_files[pvc_ref]
            vct = {
                "metadata": {"name": vol["name"]},
                "spec": {
                    "accessModes": pvc_data.get("spec", {}).get("accessModes", ["ReadWriteOnce"]),
                    "resources": {
                        "requests": {
                            "storage": f"{{{{ .Values.{value_key}.persistence.size }}}}"
                        }
                    },
                },
            }
            volume_claim_templates.append(vct)
        else:
            remaining_volumes.append(vol)

    if volume_claim_templates:
        spec["volumeClaimTemplates"] = volume_claim_templates

    spec["template"]["spec"]["volumes"] = remaining_volumes
    if not remaining_volumes:
        del spec["template"]["spec"]["volumes"]

    return deployment


# ---------------------------------------------------------------------------
# Pod → Job
# ---------------------------------------------------------------------------

def convert_to_job(pod, service_name):
    """Wrap a bare Pod spec in a Job with Helm hook annotations."""
    hook_config = JOB_SERVICES[service_name]
    labels = pod["metadata"].get("labels", {})

    job = {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": pod["metadata"]["name"],
            "labels": copy.deepcopy(labels),
            "annotations": {
                "helm.sh/hook": hook_config["hook"],
                "helm.sh/hook-weight": hook_config["hook_weight"],
                "helm.sh/hook-delete-policy": hook_config["hook_delete_policy"],
            },
        },
        "spec": {
            "backoffLimit": 1,
            "template": {
                "metadata": {
                    "labels": copy.deepcopy(labels),
                },
                "spec": {
                    "containers": pod["spec"]["containers"],
                    "restartPolicy": "OnFailure",
                },
            },
        },
    }

    if "volumes" in pod["spec"] and pod["spec"]["volumes"]:
        job["spec"]["template"]["spec"]["volumes"] = pod["spec"]["volumes"]

    return job


# ---------------------------------------------------------------------------
# Service headless conversion for StatefulSets
# ---------------------------------------------------------------------------

def make_headless_service(service_data):
    """Set clusterIP: None for headless services (used by StatefulSets)."""
    service_data["spec"]["clusterIP"] = "None"
    return service_data


# ---------------------------------------------------------------------------
# Main processing
# ---------------------------------------------------------------------------

def generate_values(env_example_path):
    """Generate values.yaml with v8.0.1 / Garage defaults."""
    values = {
        # REQUIRED: set this to the external hostname or IP where clients connect
        "externalHostname": "",
        "mongo": {
            "image": IMAGE_DEFAULTS["mongo"],
            "port": 27001,
            "replicaSet": "rs0",
            "persistence": {"size": "10Gi", "storageClass": ""},
        },
        "redis": {
            "image": IMAGE_DEFAULTS["redis"],
            "port": 6379,
            "maxMemory": "256mb",
            "persistence": {"size": "5Gi", "storageClass": ""},
        },
        "garage": {
            "image": IMAGE_DEFAULTS["garage"],
            "port": 3900,
            "rpcPort": 3901,
            "endpoint": "http://garage:3900",
            "bucket": "any-sync-files",
            "region": "us-east-1",
            # Existing Secret with keys: AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY, GARAGE_RPC_SECRET.
            # When set, the chart skips creating <fullname>-garage-credentials.
            "existingSecret": "",
            # Only used when existingSecret is empty. Override for production or use existingSecret.
            "accessKey": "any_sync_access_key",
            "secretKey": "any_sync_secret_key",
            # 64-hex-char RPC secret (generate with: openssl rand -hex 32). Required unless existingSecret is set.
            "rpcSecret": "",
            "persistence": {"size": "120Gi", "storageClass": ""},
        },
        "coordinator": {
            "image": IMAGE_DEFAULTS["coordinator"],
            "port": 1004,
            "quicPort": 1014,
            "nodePort": 30004,
            "quicNodePort": 30014,
            "limits": {
                "spaceMembersRead": 1000,
                "spaceMembersWrite": 1000,
                "sharedSpacesLimit": 1000,
            },
            "resources": {
                "limits": {"memory": "1.5Gi"},
                "requests": {"memory": "1.5Gi"},
            },
            "persistence": {"size": "1Gi", "storageClass": ""},
        },
        "filenode": {
            "image": IMAGE_DEFAULTS["filenode"],
            "port": 1005,
            "quicPort": 1015,
            "nodePort": 30005,
            "quicNodePort": 30015,
            "defaultLimit": 107374182400,
            "resources": {
                "limits": {"memory": "1.5Gi"},
                "requests": {"memory": "1.5Gi"},
            },
            "persistence": {"size": "120Gi", "storageClass": ""},
        },
        "syncNode1": {
            "image": IMAGE_DEFAULTS["syncNode1"],
            "port": 1001,
            "quicPort": 1011,
            "nodePort": 30001,
            "quicNodePort": 30011,
            "resources": {
                "limits": {"memory": "1.5Gi"},
                "requests": {"memory": "1.5Gi"},
            },
            "persistence": {"size": "10Gi", "storageClass": ""},
        },
        "syncNode2": {
            "image": IMAGE_DEFAULTS["syncNode2"],
            "port": 1002,
            "quicPort": 1012,
            "nodePort": 30002,
            "quicNodePort": 30012,
            "resources": {
                "limits": {"memory": "1.5Gi"},
                "requests": {"memory": "1.5Gi"},
            },
            "persistence": {"size": "10Gi", "storageClass": ""},
        },
        "syncNode3": {
            "image": IMAGE_DEFAULTS["syncNode3"],
            "port": 1003,
            "quicPort": 1013,
            "nodePort": 30003,
            "quicNodePort": 30013,
            "resources": {
                "limits": {"memory": "1.5Gi"},
                "requests": {"memory": "1.5Gi"},
            },
            "persistence": {"size": "10Gi", "storageClass": ""},
        },
        "consensusnode": {
            "image": IMAGE_DEFAULTS["consensusnode"],
            "port": 1006,
            "quicPort": 1016,
            "nodePort": 30006,
            "quicNodePort": 30016,
            "resources": {
                "limits": {"memory": "1.5Gi"},
                "requests": {"memory": "1.5Gi"},
            },
            "persistence": {"size": "1Gi", "storageClass": ""},
        },
        "netcheck": {
            "image": IMAGE_DEFAULTS["netcheck"],
            "enabled": True,
        },
        "init": {
            "image": IMAGE_DEFAULTS["init"],
        },
        "coordinatorBootstrap": {
            "image": IMAGE_DEFAULTS["coordinatorBootstrap"],
        },
        "exportClientConfig": {
            "image": {
                "repository": "bitnami/kubectl",
                "tag": "latest",
            },
        },
    }
    return values


def process(input_dir, output_dir, env_example_path):
    """Main processing pipeline."""
    templates_in = os.path.join(input_dir, "templates")
    templates_out = os.path.join(output_dir, "templates")
    os.makedirs(templates_out, exist_ok=True)

    all_files = load_all_yamls(templates_in)

    deployments = {}
    services = {}
    pods = {}
    pvcs = {}
    configmaps = {}

    skip_all = EXCLUDE_SERVICES | HAND_CRAFTED_SERVICES

    for filename, data in all_files:
        kind = data.get("kind", "")
        service_name = get_service_name(data)

        if kind == "PersistentVolumeClaim":
            claim_name = data.get("metadata", {}).get("name", "")
            pvcs[claim_name] = data
            continue

        if service_name in skip_all:
            print(f"  Skip ({kind}): {service_name}")
            continue

        if kind == "Deployment":
            deployments[service_name] = data
        elif kind == "Service":
            services[service_name] = data
        elif kind == "Pod":
            pods[service_name] = data
        elif kind == "ConfigMap":
            configmaps[service_name] = data

    # --- Process StatefulSets ---
    for svc_name in sorted(STATEFULSET_SERVICES):
        if svc_name not in deployments:
            print(f"  WARN: {svc_name} deployment not found, skipping StatefulSet conversion")
            continue

        dep = deployments.pop(svc_name)
        value_key = get_value_key(svc_name)

        clean_annotations(dep)
        clean_labels(dep)
        templatize_image(dep, value_key)
        templatize_resources(dep, value_key)
        templatize_ports(dep, value_key)

        statefulset = convert_to_statefulset(dep, pvcs, svc_name, value_key)
        out_name = f"{svc_name}-statefulset.yaml"
        out_path = os.path.join(templates_out, out_name)
        dump_yaml(statefulset, out_path)
        inject_storage_class_template(out_path, value_key)
        print(f"  StatefulSet: {out_name}")

        if svc_name in services:
            svc_data = services.pop(svc_name)
            clean_annotations(svc_data)
            clean_labels(svc_data)
            make_headless_service(svc_data)
            templatize_service_ports(svc_data, value_key)
            out_name = f"{svc_name}-service.yaml"
            dump_yaml(svc_data, os.path.join(templates_out, out_name))
            print(f"  Service (headless): {out_name}")

    # --- Process Jobs ---
    for svc_name in sorted(JOB_SERVICES.keys()):
        if svc_name in skip_all:
            pods.pop(svc_name, None)
            print(f"  Job: {svc_name} — skipped (hand-crafted template)")
            continue

        if svc_name not in pods:
            print(f"  WARN: {svc_name} pod not found, skipping Job conversion")
            continue

        pod = pods.pop(svc_name)
        value_key = get_value_key(svc_name)

        clean_annotations(pod)
        clean_labels(pod)
        templatize_image(pod, value_key)
        templatize_secret_mounts(pod, svc_name)

        job = convert_to_job(pod, svc_name)
        out_name = f"{svc_name}-job.yaml"
        dump_yaml(job, os.path.join(templates_out, out_name))
        print(f"  Job: {out_name}")

    # --- Process remaining Deployments ---
    for svc_name in sorted(deployments.keys()):
        dep = deployments[svc_name]
        value_key = get_value_key(svc_name)

        clean_annotations(dep)
        clean_labels(dep)
        templatize_image(dep, value_key)
        templatize_resources(dep, value_key)
        templatize_ports(dep, value_key)
        templatize_secret_mounts(dep, svc_name)

        out_name = f"{svc_name}-deployment.yaml"
        dump_yaml(dep, os.path.join(templates_out, out_name))
        print(f"  Deployment: {out_name}")

    # --- Process remaining Services ---
    for svc_name in sorted(services.keys()):
        if svc_name in NO_SERVICE:
            continue

        svc_data = services[svc_name]
        clean_annotations(svc_data)
        clean_labels(svc_data)
        templatize_service_ports(svc_data, get_value_key(svc_name))

        out_name = f"{svc_name}-service.yaml"
        dump_yaml(svc_data, os.path.join(templates_out, out_name))
        print(f"  Service: {out_name}")

    # --- Process ConfigMaps (pass through with cleanup) ---
    for svc_name in sorted(configmaps.keys()):
        cm = configmaps[svc_name]
        clean_annotations(cm)
        out_name = f"{svc_name}-configmap.yaml"
        dump_yaml(cm, os.path.join(templates_out, out_name))
        print(f"  ConfigMap: {out_name}")

    # --- Write remaining PVCs that are actually referenced ---
    used_pvcs = set()
    for root, dirs, files in os.walk(templates_out):
        for f in files:
            if not (
                f.endswith("-deployment.yaml")
                or f.endswith("-statefulset.yaml")
                or f.endswith("-job.yaml")
            ):
                continue
            with open(os.path.join(root, f), "r", encoding="utf-8") as fh:
                content = fh.read()
            for claim_name in pvcs.keys():
                if f"claimName: {claim_name}" in content:
                    used_pvcs.add(claim_name)

    for claim_name in sorted(pvcs.keys()):
        if claim_name not in used_pvcs:
            continue
        pvc_data = pvcs[claim_name]
        clean_annotations(pvc_data)
        out_name = f"{claim_name}-pvc.yaml"
        dump_yaml(pvc_data, os.path.join(templates_out, out_name))
        print(f"  PVC: {out_name}")

    # --- Generate values.yaml ---
    values = generate_values(env_example_path)
    dump_yaml(values, os.path.join(output_dir, "values.yaml"))
    print("  values.yaml generated")

    # --- Write Chart.yaml ---
    chart = {
        "apiVersion": "v2",
        "name": "any-sync",
        "description": "Helm chart for Anytype any-sync self-hosted infrastructure",
        "version": "0.2.0",
        "appVersion": "8.0.1",
        "keywords": ["anytype", "any-sync", "self-hosted", "p2p"],
        "home": "https://github.com/anyproto/any-sync-dockercompose",
        "sources": ["https://github.com/anyproto/any-sync-dockercompose"],
    }
    dump_yaml(chart, os.path.join(output_dir, "Chart.yaml"))
    print("  Chart.yaml generated")


def main():
    script_dir = os.path.dirname(os.path.abspath(__file__))
    repo_root = os.path.dirname(script_dir)

    input_dir = os.path.join(repo_root, ".tmp-chart")
    output_dir = os.path.join(repo_root, "charts", "any-sync")
    env_example = os.path.join(repo_root, ".env.example")

    if not os.path.isdir(input_dir):
        print(f"ERROR: Input directory not found: {input_dir}")
        print("Run 'kompose convert -c -o .tmp-chart' first.")
        sys.exit(1)

    print(f"Processing kompose output: {input_dir}")
    print(f"Output chart directory: {output_dir}")
    process(input_dir, output_dir, env_example)
    print("Done.")


if __name__ == "__main__":
    main()
