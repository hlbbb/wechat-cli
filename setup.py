"""Packaging for the WeChat CLI-Anything harness."""

from setuptools import find_namespace_packages, setup


setup(
    name="cli-anything-wechat",
    version="1.0.0",
    description="Agent-native CLI for Windows WeChat desktop automation",
    packages=find_namespace_packages(include=["cli_anything.*"]),
    include_package_data=True,
    package_data={
        "cli_anything.wechat": ["README.md", "skills/*.md"],
    },
    python_requires=">=3.10",
    install_requires=[
        "click>=8.0",
        "prompt_toolkit>=3.0",
        "Send2Trash>=1.8",
        "psutil>=5.9",
        "pyperclip>=1.8",
        "Pillow>=10.0",
        "numpy>=1.24",
        "requests>=2.28",
    ],
    entry_points={
        "console_scripts": [
            "cli-anything-wechat=cli_anything.wechat.wechat_cli:main",
        ],
    },
)
