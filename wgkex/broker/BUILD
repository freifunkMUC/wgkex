load("@rules_python//python:defs.bzl", "py_binary", "py_library", "py_test")
load("@pip//:requirements.bzl", "requirement")

py_library(
    name = "ipam",
    srcs = ["ipam.py", "ipam_cache.py", "ipam_json.py", "ipam_netbox.py"],
    visibility = ["//visibility:public"],
    deps = [
       "//wgkex/common:logger",
       "//wgkex/config:config",
       requirement("pynetbox"),
       requirement("requests"),
    ],
)

py_test(
    name="ipam_cache_test",
    srcs=["ipam_cache_test.py"],
    deps = [
       "//wgkex/broker:ipam",
       requirement("pynetbox"),
    ],
    size="small",
)

py_test(
    name="parker_app_test",
    srcs=["parker_app_test.py"],
    deps = [
       "//wgkex/broker:app",
       "//wgkex/broker:parker",
       "//wgkex/config:config",
       requirement("flask-mqtt"),
       requirement("paho-mqtt"),
    ],
    size="small",
)

py_test(
    name="ipam_json_test",
    srcs=["ipam_json_test.py"],
    deps = [
       "//wgkex/broker:ipam",
    ],
    size="small",
)

py_test(
    name="ipam_netbox_test",
    srcs=["ipam_netbox_test.py"],
    deps = [
       "//wgkex/broker:ipam",
    ],
    size="small",
)

py_library(
    name = "metrics",
    srcs = ["metrics.py"],
    visibility = ["//visibility:public"],
    deps = [
       "//wgkex/common:mqtt",
       "//wgkex/common:logger",
       "//wgkex/config:config",
    ],
)

py_test(
    name="metrics_test",
    srcs=["metrics_test.py"],
    deps = [
       "//wgkex/broker:metrics",
    ],
    size="small",
)

py_library(
    name = "pgw_select",
    srcs = ["pgw_select.py"],
    visibility = ["//visibility:public"],
    deps = [
       "//wgkex/common:logger",
    ],
)

py_test(
    name="pgw_select_test",
    srcs=["pgw_select_test.py"],
    deps = [
       "//wgkex/broker:pgw_select",
    ],
    size="small",
)

py_library(
    name = "assignments",
    srcs = ["assignments.py"],
    visibility = ["//visibility:public"],
)

py_test(
    name="assignments_test",
    srcs=["assignments_test.py"],
    deps = [
       "//wgkex/broker:assignments",
    ],
    size="small",
)

py_library(
    name = "parker",
    srcs = ["parker.py"],
    visibility = ["//visibility:public"],
    deps = [
       "//wgkex/common:utils",
       "//wgkex/config:config",
    ],
)

py_test(
    name="parker_test",
    srcs=["parker_test.py"],
    deps = [
       "//wgkex/broker:app",
       "//wgkex/broker:parker",
       "//wgkex/broker:signer",
       "//wgkex/config:config",
       requirement("paho-mqtt"),
    ],
    size="small",
)

py_test(
    name="signer_test",
    srcs=["signer_test.py"],
    deps = [
       "//wgkex/broker:signer",
       "//wgkex/config:config",
       requirement("cryptography"),
    ],
    size="small",
)

py_test(
    name="startup_test",
    srcs=["startup_test.py"],
    deps = [
       "//wgkex/broker:app",
       "//wgkex/broker:parker",
       "//wgkex/config:config",
       requirement("flask-mqtt"),
    ],
    size="small",
)

py_library(
    name = "signer",
    srcs = ["signer.py"],
    visibility = ["//visibility:public"],
    deps = [
       "//wgkex/config:config",
       requirement("cryptography")
    ],
)

py_binary(
    name="app",
    srcs=["app.py"],
    data=["templates/index.html"],
    visibility=["//visibility:public"],
    deps=[
        requirement("flask"),
        requirement("flask-mqtt"),
        requirement("prometheus-client"),
        requirement("waitress"),
        "//wgkex/broker:ipam",
        "//wgkex/broker:signer",
        "//wgkex/config:config",
        "//wgkex/common:keylist",
        "//wgkex/common:logger",
        "//wgkex/common:mqtt",
        "//wgkex/common:subscriptions",
        "//wgkex/common:utils",
        ":assignments",
        ":metrics",
        ":observability",
        ":parker",
        ":pgw_select",
        ":ratelimit",
    ],
)

py_library(
    name = "observability",
    srcs = ["observability.py"],
    visibility = ["//visibility:public"],
    deps = [
       requirement("prometheus-client"),
       ":metrics",
    ],
)

py_test(
    name="app_test",
    srcs=["app_test.py"],
    deps=[
        "//wgkex/broker:app",
        "//wgkex/common:mqtt",
        "//wgkex/config:config",
        requirement("waitress"),
    ],
    size="small",
)

py_library(
    name = "ratelimit",
    srcs = ["ratelimit.py"],
    visibility = ["//visibility:public"],
)

py_test(
    name="ratelimit_test",
    srcs=["ratelimit_test.py"],
    deps = [
       "//wgkex/broker:ratelimit",
    ],
    size="small",
)

py_test(
    name="openapi_test",
    srcs=["openapi_test.py", "app_test.py"],
    data=["//Docs:openapi.yaml"],
    deps=[
        requirement("PyYAML"),
        "//wgkex/broker:app",
        "//wgkex/common:mqtt",
        "//wgkex/config:config",
    ],
    size="small",
)
