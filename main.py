import os
import os.path
import json
import logging
import pathlib
import sqlite3
from urllib.parse import unquote
import subprocess
from ulauncher.api.client.Extension import Extension
from ulauncher.api.client.EventListener import EventListener
from ulauncher.api.shared.event import (
	KeywordQueryEvent,
	ItemEnterEvent,
	PreferencesEvent,
	PreferencesUpdateEvent,
)
from ulauncher.api.shared.item.ExtensionResultItem import ExtensionResultItem
from ulauncher.api.shared.item.ExtensionSmallResultItem import ExtensionSmallResultItem
from ulauncher.api.shared.action.RenderResultListAction import RenderResultListAction
from ulauncher.api.shared.action.HideWindowAction import HideWindowAction
from ulauncher.api.shared.action.ExtensionCustomAction import ExtensionCustomAction
from rapidfuzz import process, fuzz

logger = logging.getLogger(__name__)


class Utils:
	@staticmethod
	def get_path(filename, from_home=False):
		base_dir = pathlib.Path.home() if from_home else pathlib.Path(
			__file__).parent.absolute()
		return os.path.join(base_dir, filename)


class Code:
	path_dirs = ("/usr/bin", "/bin", "/snap/bin")
	variants = ("Code", "VSCodium")

	def __init__(self):
		self.installed_path = None
		self.config_path = None
		self.global_state_db = None
		self.storage_json = None

		logger.debug('locating installation and config directories')
		for path in (pathlib.Path(path_dir) for path_dir in Code.path_dirs):
			for variant in Code.variants:
				installed_path = path / variant.lower()
				config_path = pathlib.Path.home() / ".config" / variant
				logger.debug('evaluating installation dir %s and config dir %s',
				             installed_path, config_path)
				if installed_path.exists() and config_path.exists() and (config_path / "User" / "globalStorage" / "storage.json").exists():
					logger.debug('found installation dir %s and config dir %s',
					             installed_path, config_path)
					self.installed_path = installed_path
					self.config_path = config_path
					self.global_state_db = config_path / 'User' / 'globalStorage' / 'state.vscdb'
					self.storage_json = config_path / 'User' / 'globalStorage' / 'storage.json'
					return

		logger.warning('Unable to find VS Code installation and config directory')

	def is_installed(self):
		return bool(self.installed_path)

	def get_recents(self):
		recents = []
		loaders = (
			('global state database', self.get_recents_global_state),
			('storage.json (legacy)', self.get_recents_legacy),
			('storage.json', self.get_recents_storage_json),
			('workspace storage', self.get_recents_workspace_storage),
		)

		for source_name, loader in loaders:
			try:
				source_recents = loader()
			except Exception:
				logger.exception('getting recents from %s failed', source_name)
				continue

			if source_recents:
				logger.debug('loaded %d recents from %s', len(source_recents), source_name)
				recents.extend(source_recents)

		return self.dedupe_recents(recents)

	def get_recents_global_state(self):
		if not self.global_state_db or not self.global_state_db.exists():
			return []

		logger.debug('connecting to global state database %s', self.global_state_db)
		con = sqlite3.connect(self.global_state_db)
		cur = con.cursor()
		cur.execute(
			'SELECT value FROM ItemTable WHERE key = "history.recentlyOpenedPathsList"')
		row = cur.fetchone()
		if not row:
			logger.debug('global state database does not contain history.recentlyOpenedPathsList')
			return []

		json_code, = row
		paths_list = json.loads(json_code)
		entries = paths_list.get('entries', [])
		logger.debug('found %d entries in global state database', len(entries))
		return self.parse_entry_paths(entries)

	def get_recents_legacy(self):
		"""
		For Visual Studio Code versions before 1.64
		:uri https://code.visualstudio.com/updates/v1_64
		"""
		if not self.storage_json or not self.storage_json.exists():
			return []

		logger.debug('loading storage.json')
		storage = json.load(self.storage_json.open("r"))
		entries = storage.get("openedPathsList", {}).get("entries", [])
		logger.debug('found %d entries in storage.json', len(entries))
		return self.parse_entry_paths(entries)

	def get_recents_storage_json(self):
		if not self.storage_json or not self.storage_json.exists():
			return []

		logger.debug('loading storage.json for current VS Code recents')
		storage = json.load(self.storage_json.open("r"))
		recents = []

		last_active_window = storage.get("windowsState", {}).get("lastActiveWindow", {})
		last_active_folder = last_active_window.get("folder")
		if last_active_folder:
			recents.append(self.make_recent(last_active_folder, "folder", "--folder-uri"))

		backup_workspaces = storage.get("backupWorkspaces", {})
		for folder in backup_workspaces.get("folders", []):
			folder_uri = folder.get("folderUri")
			if folder_uri:
				recents.append(self.make_recent(folder_uri, "folder", "--folder-uri"))

		for workspace in backup_workspaces.get("workspaces", []):
			config_path = workspace.get("configPath") or workspace.get("workspaceUri")
			if config_path:
				recents.append(self.make_recent(config_path, "workspace", "--file-uri"))

		for workspace_uri in storage.get("profileAssociations", {}).get("workspaces", {}):
			recents.append(self.make_recent(workspace_uri, "folder", "--folder-uri"))

		return recents

	def get_recents_workspace_storage(self):
		if not self.config_path:
			return []

		workspace_storage = self.config_path / "User" / "workspaceStorage"
		if not workspace_storage.exists():
			return []

		recents = []
		workspace_files = sorted(
			workspace_storage.glob("*/workspace.json"),
			key=lambda path: path.stat().st_mtime,
			reverse=True,
		)

		for workspace_file in workspace_files:
			try:
				workspace = json.load(workspace_file.open("r"))
			except Exception:
				logger.exception('loading workspace file failed: %s', workspace_file)
				continue

			folder_uri = workspace.get("folder")
			if folder_uri:
				recents.append(self.make_recent(folder_uri, "folder", "--folder-uri"))

			config_path = workspace.get("configPath") or workspace.get("workspace")
			if config_path:
				recents.append(self.make_recent(config_path, "workspace", "--file-uri"))

		return recents

	@staticmethod
	def parse_entry_paths(entries):
		recents = []
		for path in entries:
			if "folderUri" in path:
				uri = path["folderUri"]
				icon = "folder"
				option = "--folder-uri"
			elif "fileUri" in path:
				uri = path["fileUri"]
				icon = "file"
				option = "--file-uri"
			elif "workspace" in path:
				uri = path["workspace"]["configPath"]
				icon = "workspace"
				option = "--file-uri"
			else:
				logger.warning('entry not recognized: %s', path)
				continue

			label = path["label"] if "label" in path else uri.split("/")[-1]
			recents.append({
				"uri":    uri,
				"label":  label,
				"icon":   icon,
				"option": option,
			})
		return recents

	@staticmethod
	def make_recent(uri, icon, option):
		return {
			"uri": uri,
			"label": Code.label_from_uri(uri),
			"icon": icon,
			"option": option,
		}

	@staticmethod
	def label_from_uri(uri):
		return unquote(uri.rstrip("/").split("/")[-1])

	@staticmethod
	def dedupe_recents(recents):
		unique_recents = []
		seen_uris = set()
		for recent in recents:
			uri = recent.get("uri")
			if not uri or uri in seen_uris:
				continue
			seen_uris.add(uri)
			unique_recents.append(recent)
		return unique_recents

	def open_vscode(self, recent, excluded_env_vars):
		if not self.is_installed():
			return
		# Get the current environment variables
		current_env = os.environ.copy()

		# Remove the environment variables that we don't want to pass to the new process if any
		if excluded_env_vars:
			for env_var in excluded_env_vars.split(','):
				env_to_exclude = env_var.strip()
				if env_to_exclude in current_env:
					del current_env[env_to_exclude]

		# Start the new process with the modified environment
		subprocess.run([self.installed_path, recent['option'], recent['uri']], env=current_env)


class CodeExtension(Extension):
	keyword = None
	excluded_env_vars = None
	code = None

	def __init__(self):
		super(CodeExtension, self).__init__()
		self.subscribe(KeywordQueryEvent, KeywordQueryEventListener())
		self.subscribe(ItemEnterEvent, ItemEnterEventListener())
		self.subscribe(PreferencesEvent, PreferencesEventListener())
		self.subscribe(PreferencesUpdateEvent, PreferencesUpdateEventListener())
		self.code = Code()

	def get_ext_result_items(self, query):
		query_raw = query
		query = query.lower() if query else ""
		recents = self.code.get_recents() or []
		items = []
		data = []
		label_matches = process.extract(query, choices=map(
			lambda c: c["label"], recents), limit=20, scorer=fuzz.partial_ratio)
		uri_matches = process.extract(query, choices=map(
			lambda c: c["uri"], recents), limit=20, scorer=fuzz.partial_ratio)
		for match in label_matches:
			recent = next((c for c in recents if c["label"] == match[0]), None)
			if (recent is not None and match[1] > 95):
				data.append(recent)
		for match in uri_matches:
			recent = next((c for c in recents if c["uri"] == match[0]), None)
			existing = next((c for c in data if c["uri"] == recent["uri"]), None)
			if (recent is not None and existing is None):
				data.append(recent)	
		if query_raw.strip() != "":
			items.append(
				ExtensionSmallResultItem(
					icon=Utils.get_path(f"images/icon.svg"),
					name=query_raw,
					on_enter=ExtensionCustomAction({'option': '', 'uri':query_raw}),
				)
			)
		for recent in data[:20]:
			items.append(
				ExtensionSmallResultItem(
					icon=Utils.get_path(f"images/{recent['icon']}.svg"),
					name=unquote(recent["label"]),
					on_enter=ExtensionCustomAction(recent),
				)
			)
		return items


class KeywordQueryEventListener(EventListener):
	def on_event(self, event, extension):
		items = []

		if not extension.code.is_installed():
			items.append(
				ExtensionResultItem(
					icon=Utils.get_path("images/icon.svg"),
					name="No VS Code?",
					description="Can't find the VS Code's `code` command in your system :(",
					highlightable=False,
					on_enter=HideWindowAction(),
				)
			)
			return RenderResultListAction(items)

		argument = event.get_argument() or ""
		items.extend(extension.get_ext_result_items(argument))
		return RenderResultListAction(items)


class ItemEnterEventListener(EventListener):
	def on_event(self, event, extension):
		recent = event.get_data()
		extension.code.open_vscode(recent, extension.excluded_env_vars)


class PreferencesEventListener(EventListener):
	def on_event(self, event, extension):
		extension.keyword = extension.preferences.get("code_kw", "code")
		extension.excluded_env_vars = event.preferences.get(
			"excluded_env_vars",
			extension.preferences.get("excluded_env_vars", "")
		)


class PreferencesUpdateEventListener(EventListener):
	def on_event(self, event, extension):
		if event.id == "code_kw":
			extension.keyword = event.new_value
		if event.id == "excluded_env_vars":
			extension.excluded_env_vars = event.new_value


if __name__ == "__main__":
	CodeExtension().run()
