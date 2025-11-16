#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ChatwootMigrator - Backup y restauración (versión sin paginación en conversaciones)
"""

from __future__ import annotations
import sys
import os
import json
import zipfile
import tempfile
import traceback
import csv
from datetime import datetime
from typing import Dict, Any, List, Optional
import time
import requests
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QLabel, QLineEdit, QPushButton,
    QVBoxLayout, QHBoxLayout, QGroupBox, QCheckBox, QTextEdit, QFileDialog,
    QMessageBox, QProgressBar, QGridLayout, QStackedWidget, QComboBox, QFrame
)
from PySide6.QtGui import (
    QFontDatabase, QFont, QColor, QIcon, QLinearGradient, QBrush, QPalette
)
from PySide6.QtCore import Qt, QThread, Signal, Slot, QObject, QTimer
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QStyle

# ---------------- Configuración ----------------
ROOT = os.path.dirname(__file__)
RES_DIR = os.path.join(ROOT, "resources")
LOG_DIR = os.path.join(ROOT, "logs")
os.makedirs(RES_DIR, exist_ok=True)
os.makedirs(LOG_DIR, exist_ok=True)

APP_NAME = "ChatwootMigrator"
WINDOW_WIDTH = 850
WINDOW_HEIGHT = 600
MAX_CONVERSATIONS = 5000

ENDPOINTS = {
    "canned": "/api/v1/accounts/{account_id}/canned_responses",
    "labels": "/api/v1/accounts/{account_id}/labels",
    "inboxes": "/api/v1/accounts/{account_id}/inboxes",
    "agents": "/api/v1/accounts/{account_id}/agents",
    "invite_agent": "/api/v1/accounts/{account_id}/invitations",
    "contacts": "/api/v1/accounts/{account_id}/contacts",
    "contacts_search": "/api/v1/accounts/{account_id}/contacts/search",
    "conversations_list": "/api/v1/accounts/{account_id}/conversations",
}

MODULE_KEYS = ["canned", "labels", "inboxes", "agents", "contacts", "conversations"]

# ---------------- Helpers ----------------
def ensure_dirs():
    os.makedirs(LOG_DIR, exist_ok=True)
    os.makedirs(RES_DIR, exist_ok=True)

def log_path():
    return os.path.join(LOG_DIR, f"chatwoot_migrator_{datetime.utcnow().date().isoformat()}.log")

def write_log_line(line: str):
    try:
        with open(log_path(), "a", encoding="utf-8") as f:
            f.write(f"[{datetime.utcnow().isoformat()}Z] {line}\n")
    except Exception:
        pass

def safe_dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2)

# ---------------- Logger UI wrapper ----------------
class UILogger:
    def __init__(self, ui_append_fn):
        ensure_dirs()
        self.ui_append = ui_append_fn

    def info(self, text: str):
        msg = f"[{datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')}] {text}"
        try:
            self.ui_append(msg)
        except Exception:
            pass
        write_log_line(text)

# ---------------- Worker: Backup (paginación robusta + mensajes completos con cursor 'after') ----------------

class BackupWorker(QObject):
    progress_text = Signal(str)
    progress_percent = Signal(int)
    finished = Signal(str)
    failed = Signal(str)

    def __init__(self, base_url: str, account_id: str, token: str,
                 modules: Dict[str, bool], out_path: str, max_conversations: int = 1000):
        super().__init__()
        self.base_url = (base_url or "").rstrip("/")
        self.account_id = account_id
        self.token = token
        self.modules = modules
        self.out_path = out_path
        self._stopped = False
        self.max_conversations = int(max_conversations)

        # headers (diferentes entre cloud y self-hosted)
        if "chatwoot.com" in self.base_url or "app.chatwoot" in self.base_url:
            self.headers = {"Authorization": f"Bearer {self.token}", "Accept": "application/json"}
        else:
            self.headers = {"api_access_token": self.token, "Accept": "application/json"}

    def stop(self):
        self._stopped = True

    def interrupted(self) -> bool:
        try:
            thr = QThread.currentThread()
            if hasattr(thr, "isInterruptionRequested") and thr.isInterruptionRequested():
                return True
        except Exception:
            pass
        return self._stopped

    def _get(self, path: str, params: Optional[dict] = None, timeout: int = 30):
        url = f"{self.base_url}{path}"
        return requests.get(url, headers=self.headers, params=params or {}, timeout=timeout)

    def _extract_list(self, data):
        """Detecta y devuelve una lista desde distintos formatos de Chatwoot."""
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            if "data" in data and isinstance(data["data"], dict) and "payload" in data["data"]:
                return data["data"]["payload"]
            if "payload" in data and isinstance(data["payload"], list):
                return data["payload"]
            if "data" in data and isinstance(data["data"], list):
                return data["data"]
            if "data" in data and isinstance(data["data"], str):
                try:
                    inner = json.loads(data["data"])
                    if isinstance(inner, dict) and "payload" in inner:
                        return inner["payload"]
                    elif isinstance(inner, list):
                        return inner
                except Exception:
                    pass
        return []

    def fetch_paginated(self, path_template: str, friendly: str,
                        per_page: int = 50, limit: Optional[int] = None,
                        max_pages: int = 200, delay_s: float = 0.3) -> List[Any]:
        """Descarga todas las páginas de cualquier módulo normal (no mensajes)."""
        results: List[Any] = []
        seen_ids = set()
        page = 1
        while not self.interrupted() and page <= max_pages:
            path = path_template.format(account_id=self.account_id)
            self.progress_text.emit(f"→ {friendly}: página {page}")
            try:
                r = self._get(path, params={"page": page, "per_page": per_page}, timeout=60)
            except Exception as e:
                self.progress_text.emit(f"Error conectando {friendly} página {page}: {e}")
                break

            if r.status_code != 200:
                self.progress_text.emit(f"Error HTTP {r.status_code} en {friendly} página {page}: {r.text}")
                break

            data = r.json()
            items = self._extract_list(data)
            if not items:
                self.progress_text.emit(f"Sin resultados en página {page}. Fin.")
                break

            new_items = []
            for it in items:
                if isinstance(it, dict) and "id" in it:
                    if it["id"] in seen_ids:
                        continue
                    seen_ids.add(it["id"])
                new_items.append(it)

            if not new_items:
                self.progress_text.emit(f"Página {page} sin nuevos elementos. Fin.")
                break

            results.extend(new_items)
            self.progress_text.emit(f"{len(new_items)} items nuevos en página {page} (total {len(results)})")

            if limit and len(results) >= limit:
                self.progress_text.emit(f"Límite de {limit} alcanzado, deteniendo paginación.")
                break

            page += 1
            time.sleep(delay_s)

        return results[:limit] if limit else results

    def fetch_all_messages(self, conversation_id: int) -> List[dict]:
        """
        Descarga todos los mensajes de una conversación usando paginación descendente (?before=<id>).
        Es la forma correcta para servidores Chatwoot que no incluyen meta.next_page ni after.
        """
        all_msgs = []
        before_id = None
        block = 1
        per_page = 50  # puedes subirlo hasta 100 si tu servidor lo permite

        while not self.interrupted():
            params = {"per_page": per_page}
            if before_id:
                params["before"] = before_id

            path = f"/api/v1/accounts/{self.account_id}/conversations/{conversation_id}/messages"
            self.progress_text.emit(f"→ Mensajes de {conversation_id}: bloque {block} (before={before_id})")

            try:
                r = self._get(path, params=params, timeout=60)
                if r.status_code != 200:
                    self.progress_text.emit(f"Error HTTP {r.status_code} al obtener mensajes de {conversation_id}")
                    break

                data = r.json()
                msgs = []
                if isinstance(data, dict):
                    if "payload" in data and isinstance(data["payload"], list):
                        msgs = data["payload"]
                    elif "data" in data and isinstance(data["data"], list):
                        msgs = data["data"]
                elif isinstance(data, list):
                    msgs = data

                count = len(msgs)
                if count == 0:
                    self.progress_text.emit(f"Sin más mensajes (bloque {block}). Fin.")
                    break

                self.progress_text.emit(f"Bloque {block}: {count} mensajes obtenidos (total {len(all_msgs) + count})")

                # Vincular conversación y agregar
                for m in msgs:
                    if isinstance(m, dict):
                        m["conversation_id"] = conversation_id
                all_msgs.extend(msgs)

                # Tomar el ID del PRIMER mensaje para ir hacia atrás
                before_id = msgs[0].get("id")
                block += 1
                time.sleep(0.3)

            except Exception as e:
                self.progress_text.emit(f"Error en mensajes de {conversation_id}: {e}")
                break

        # Invertir para que queden en orden cronológico (del más antiguo al más nuevo)
        all_msgs.reverse()
        self.progress_text.emit(f"Total final de mensajes descargados para {conversation_id}: {len(all_msgs)}")
        return all_msgs


    @Slot()
    def run(self):
        try:
            self.progress_text.emit("Iniciando backup...")
            enabled = [k for k, v in self.modules.items() if v]
            if not enabled:
                self.progress_text.emit("No hay módulos seleccionados.")
                self.finished.emit(self.out_path)
                return

            data_saved: Dict[str, Any] = {}
            total = len(enabled)
            done = 0

            for module_key in enabled:
                if self.interrupted():
                    self.progress_text.emit("Backup cancelado por el usuario.")
                    self.finished.emit("Cancelado")
                    return

                self.progress_text.emit(f"Descargando módulo: {module_key}")

                if module_key == "conversations":
                    # Conversaciones paginadas
                    conversations = self.fetch_paginated(
                        ENDPOINTS["conversations_list"],
                        "Conversaciones",
                        per_page=50,
                        limit=self.max_conversations,
                        max_pages=400,
                        delay_s=0.3
                    )
                    data_saved["conversations"] = conversations
                    total_conv = len(conversations)
                    self.progress_text.emit(f"Conversaciones totales descargadas: {total_conv}")

                    # Mensajes por conversación (con cursor after)
                    all_messages = []
                    for idx, conv in enumerate(conversations, start=1):
                        if self.interrupted():
                            self.progress_text.emit("Backup cancelado por el usuario.")
                            self.finished.emit("Cancelado")
                            return

                        conv_id = conv.get("id")
                        if not conv_id:
                            continue

                        self.progress_text.emit(f"Descargando mensajes de conversación {conv_id} ({idx}/{total_conv})...")
                        msgs = self.fetch_all_messages(conv_id)
                        conv["messages"] = msgs
                        all_messages.extend(msgs)
                        self.progress_percent.emit(int((idx / max(1, total_conv)) * 100))

                    data_saved["_messages_flat"] = all_messages
                    self.progress_text.emit(f"Total de mensajes descargados: {len(all_messages)}")

                else:
                    # Otros módulos normales
                    ep = ENDPOINTS.get(module_key)
                    if not ep:
                        self.progress_text.emit(f"Sin endpoint para {module_key}, saltando.")
                        data_saved[module_key] = []
                    else:
                        try:
                            items = self.fetch_paginated(
                                ep, module_key,
                                per_page=50,
                                limit=None,
                                max_pages=400,
                                delay_s=0.3
                            )
                            data_saved[module_key] = items
                        except Exception as e:
                            self.progress_text.emit(f"Error al descargar {module_key}: {e}")
                            data_saved[module_key] = []

                done += 1
                self.progress_percent.emit(int(done / total * 100))

            # Empaquetar ZIP
            self.progress_text.emit("Empaquetando ZIP final...")
            with zipfile.ZipFile(self.out_path, "w", zipfile.ZIP_DEFLATED) as zf:
                meta = {
                    "exported_at": datetime.utcnow().isoformat() + "Z",
                    "base_url": self.base_url,
                    "account_id": self.account_id,
                    "modules": enabled,
                }
                zf.writestr("metadata.json", safe_dumps(meta))
                for key, content in data_saved.items():
                    if key == "_messages_flat":
                        import io
                        buf = io.StringIO()
                        writer = csv.writer(buf)
                        writer.writerow(["conversation_id", "sender_type", "content", "created_at"])
                        for r in content:
                            if isinstance(r, dict):
                                text = (r.get("content") or "").replace("\n", " ").replace("\r", " ")
                                writer.writerow([
                                    r.get("conversation_id"),
                                    r.get("sender_type"),
                                    text,
                                    r.get("created_at"),
                                ])
                        zf.writestr("messages.csv", buf.getvalue())
                    else:
                        zf.writestr(f"{key}.json", safe_dumps(content))
                        if key == "contacts" and isinstance(content, list):
                            import io
                            buf = io.StringIO()
                            w = csv.writer(buf)
                            w.writerow(["id", "name", "phone_number", "email"])
                            for c in content:
                                if isinstance(c, dict):
                                    w.writerow([
                                        c.get("id", ""),
                                        c.get("name", ""),
                                        c.get("phone_number", ""),
                                        c.get("email", ""),
                                    ])
                            zf.writestr("contacts.csv", buf.getvalue())

            self.progress_percent.emit(100)
            self.progress_text.emit(f"Backup completado: {self.out_path}")
            self.finished.emit(self.out_path)

        except Exception as e:
            tb = traceback.format_exc()
            self.failed.emit(f"Error en BackupWorker: {e}\n{tb}")
# ---------------- Worker: Restore  ----------------

class RestoreWorker(QObject):
    progress_text = Signal(str)
    progress_percent = Signal(int)
    finished = Signal(list)
    failed = Signal(str)

    def __init__(self, base_url: str, account_id: str, token: str, zip_path: str, modules_to_restore: List[str], strategy: str = "rename"):
        super().__init__()
        self.base_url = (base_url or "").rstrip("/")
        self.account_id = account_id
        self.token = token
        self.zip_path = zip_path
        self.modules = modules_to_restore
        self.strategy = strategy
        self._stopped = False

        if "chatwoot.com" in self.base_url or "app.chatwoot" in self.base_url:
            self.headers = {"Authorization": f"Bearer {self.token}", "Accept": "application/json", "Content-Type": "application/json"}
        else:
            self.headers = {"api_access_token": self.token, "Accept": "application/json", "Content-Type": "application/json"}

    def stop(self):
        self._stopped = True

    def interrupted(self) -> bool:
        try:
            thr = QThread.currentThread()
            if hasattr(thr, "isInterruptionRequested") and thr.isInterruptionRequested():
                return True
        except Exception:
            pass
        return self._stopped

    def _post(self, path: str, payload: dict, timeout: int = 30):
        url = f"{self.base_url}{path}"
        return requests.post(url, headers=self.headers, json=payload, timeout=timeout)

    def _extract_list(self, data):
        """Detecta y devuelve una lista desde distintos formatos de Chatwoot."""
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            if "data" in data and isinstance(data["data"], list):
                return data["data"]
            if "payload" in data and isinstance(data["payload"], list):
                return data["payload"]
        return []
    def _find_agent_by_email(self, email: str):
        """Busca un agente por email"""
        try:
            agents_path = ENDPOINTS["agents"].format(account_id=self.account_id)
            response = requests.get(f"{self.base_url}{agents_path}", headers=self.headers, timeout=30)
            
            if response.status_code == 200:
                agents = self._extract_list(response.json())
                for agent in agents:
                    if agent.get('email') == email:
                        return agent
            return None
        except Exception:
            return None
        
    def _get_default_inbox(self):
        """Obtiene el primer inbox disponible"""
        try:
            inboxes_path = ENDPOINTS["inboxes"].format(account_id=self.account_id)
            response = requests.get(f"{self.base_url}{inboxes_path}", headers=self.headers, timeout=30)
            
            if response.status_code == 200:
                data = response.json()
                inboxes = self._extract_list(data)
                if inboxes:
                    return inboxes[0]
            return None
        except Exception:
            return None

    def _find_contact_by_phone(self, phone_number: str):
        """Busca un contacto por phone_number"""
        try:
            search_path = ENDPOINTS["contacts_search"].format(account_id=self.account_id)
            search_payload = {"q": phone_number}
            response = requests.get(f"{self.base_url}{search_path}", headers=self.headers, params=search_payload, timeout=30)
            
            if response.status_code == 200:
                contacts = self._extract_list(response.json())
                if contacts:
                    return contacts[0].get('id')
            return None
        except Exception:
            return None

    def _restore_messages_to_conversation(self, conversation_id: int, messages: list):
        """Restaura mensajes a una conversación (recuperación de emergencia)"""
        try:
            restored_count = 0
            for msg in messages:
                if self.interrupted():
                    break
                    
                message_payload = {
                    "content": msg.get('content', ''),
                    "message_type": "incoming",
                    "private": False
                }
                
                msg_path = f"/api/v1/accounts/{self.account_id}/conversations/{conversation_id}/messages"
                response = requests.post(f"{self.base_url}{msg_path}", headers=self.headers, json=message_payload, timeout=30)
                
                if response.status_code in (200, 201):
                    restored_count += 1
                    
            if restored_count > 0:
                self.progress_text.emit(f"💬 {restored_count} mensajes restaurados")
                    
        except Exception:
            pass  # Silenciar errores en recuperación de emergencia

    def _restore_conversations_with_mapping(self, tmpdir: str, contact_phone_mapping: dict) -> bool:
        """Recuperación de emergencia de conversaciones"""
        try:
            conv_file = os.path.join(tmpdir, "conversations.json")
            msg_file = os.path.join(tmpdir, "messages.csv")  
            
            if not os.path.exists(conv_file) or not os.path.exists(msg_file):
                self.progress_text.emit("⚠️  Datos de conversaciones incompletos en el backup")
                return False
                
            with open(conv_file, "r", encoding="utf-8") as f:
                conversations = json.load(f)
                
            self.progress_text.emit(f"📋 Iniciando recuperación de {len(conversations)} conversaciones...")

            # Leer mensajes
            messages_by_conv = {}
            with open(msg_file, "r", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    conv_id = row.get("conversation_id")
                    if conv_id:
                        if conv_id not in messages_by_conv:
                            messages_by_conv[conv_id] = []
                        messages_by_conv[conv_id].append(row)
            
            default_inbox = self._get_default_inbox()
            if not default_inbox:
                self.progress_text.emit("❌ No se pudo acceder a los buzones")
                return False
                
            inbox_id = default_inbox.get('id')
            success_count = 0
            
            for conv in conversations:
                if self.interrupted():
                    break
                    
                try:
                    contact_info = conv.get('meta', {}).get('sender', {})
                    contact_phone = contact_info.get('phone_number')
                    
                    if not contact_phone:
                        continue
                    
                    new_contact_id = contact_phone_mapping.get(contact_phone)
                    if not new_contact_id:
                        continue
                    
                    # Crear conversación de emergencia
                    conv_payload = {
                        "inbox_id": inbox_id,
                        "contact_id": new_contact_id,
                        "status": "open",
                        "assignee_id": None,
                        "custom_attributes": conv.get("custom_attributes", {})
                    }
                    
                    conv_path = ENDPOINTS["conversations_list"].format(account_id=self.account_id)
                    response = requests.post(f"{self.base_url}{conv_path}", headers=self.headers, json=conv_payload, timeout=30)
                    
                    if response.status_code in (200, 201):
                        new_conv = response.json()
                        success_count += 1
                        
                        # Restaurar mensajes
                        original_conv_id = str(conv.get('id'))
                        if original_conv_id in messages_by_conv:
                            self._restore_messages_to_conversation(new_conv['id'], messages_by_conv[original_conv_id])
                            
                except Exception:
                    continue  # Continuar con siguiente conversación en recuperación de emergencia
            
            self.progress_text.emit(f"🆘 Recuperación de emergencia: {success_count} conversaciones recreadas")
            return success_count > 0
            
        except Exception:
            return False

    @Slot()
    def run(self):
        try:
            tmpdir = tempfile.mkdtemp(prefix="chatwoot_restore_")
            with zipfile.ZipFile(self.zip_path, "r") as zf:
                zf.extractall(tmpdir)

            imported = []
            total_modules = len(self.modules)
            done_modules = 0
            
            # 🔹 FASE 1: Restauración de contactos (normal)
            contact_phone_mapping = {}
            if "contacts" in self.modules:
                self.progress_text.emit("👥 Restaurando contactos...")
                contact_file = os.path.join(tmpdir, "contacts.json")
                if os.path.exists(contact_file):
                    with open(contact_file, "r", encoding="utf-8") as f:
                        contacts = json.load(f)
                    
                    restored_contacts = 0
                    for contact in contacts:
                        if self.interrupted():
                            break
                            
                        phone_number = contact.get('phone_number')
                        if phone_number:
                            contact_payload = {
                                "name": contact.get("name", ""),
                                "email": contact.get("email"),
                                "phone_number": phone_number,
                                "additional_attributes": contact.get("additional_attributes", {}),
                                "custom_attributes": contact.get("custom_attributes", {}),
                            }
                            contact_payload = {k: v for k, v in contact_payload.items() if v is not None}
                            
                            # Aplicar estrategia de rename
                            if self.strategy == "rename" and contact_payload.get("phone_number"):
                                contact_payload["name"] = f"{contact_payload['name']} (Restaurado)"
                            
                            try:
                                r = self._post(ENDPOINTS["contacts"].format(account_id=self.account_id), contact_payload)
                                
                                if r.status_code in (200, 201):
                                    new_contact = r.json()
                                    new_contact_id = new_contact.get('payload', {}).get('contact', {}).get('id')
                                    
                                    if new_contact_id:
                                        contact_phone_mapping[phone_number] = new_contact_id
                                        restored_contacts += 1
                                
                                elif r.status_code == 422 and self.strategy == "skip":
                                    existing_contact_id = self._find_contact_by_phone(phone_number)
                                    if existing_contact_id:
                                        contact_phone_mapping[phone_number] = existing_contact_id
                                        restored_contacts += 1
                                        
                            except Exception:
                                continue
                    
                    self.progress_text.emit(f"✅ {restored_contacts} contactos restaurados")
                
                imported.append("contacts")
                done_modules += 1
                self.progress_percent.emit(int(done_modules / total_modules * 100))

            # 🔹 FASE 2: Restauración de módulos normales
            normal_modules = [m for m in self.modules if m not in ["conversations", "contacts"]]
            
            for module_key in normal_modules:
                if self.interrupted():
                    self.progress_text.emit("⏹️  Restauración cancelada")
                    self.finished.emit(imported)
                    return

                file_path = os.path.join(tmpdir, f"{module_key}.json")
                if not os.path.exists(file_path):
                    done_modules += 1
                    self.progress_percent.emit(int(done_modules / total_modules * 100))
                    continue

                with open(file_path, "r", encoding="utf-8") as fh:
                    try:
                        items = json.load(fh)
                    except Exception:
                        items = []

                self.progress_text.emit(f"🔄 Restaurando {module_key}...")
                restored_count = 0
                
                for it in items:
                    if self.interrupted():
                        break
                    
                    try:
                        if module_key == "agents":
                            email = it.get("email")
                            name = it.get("name") or it.get("available_name")
                            role = it.get("role", "agent")
                            
                            if email:
                                # Verificar si el agente ya existe
                                existing_agent = self._find_agent_by_email(email)
                                
                                if existing_agent:
                                    if self.strategy == "skip":
                                        self.progress_text.emit(f"⏭️ Agente {email} ya existe, saltando")
                                        restored_count += 1
                                    else:
                                        self.progress_text.emit(f"⚠️ Agente {email} ya existe")
                                else:
                                    # ✅ CREAR AGENTE DIRECTAMENTE CON confirmed: true
                                    agent_payload = {
                                        "email": email,
                                        "name": name or email.split('@')[0],
                                        "role": role,
                                        "confirmed": True,  # ✅ CRUCIAL - Evita confirmación por email
                                        "availability": "offline"
                                    }
                                    
                                    # Agregar campos opcionales si existen
                                    if it.get("custom_attributes"):
                                        agent_payload["custom_attributes"] = it.get("custom_attributes")
                                    if it.get("availability_status"):
                                        agent_payload["availability"] = it.get("availability_status")
                                    
                                    r = self._post(ENDPOINTS["agents"].format(account_id=self.account_id), agent_payload)
                                    
                                    if r.status_code in (200, 201):
                                        restored_count += 1
                                        self.progress_text.emit(f"✅ Agente {email} creado (confirmado)")
                                    elif r.status_code == 422:
                                        # Si falla, intentar con el endpoint de invitaciones como fallback
                                        self.progress_text.emit(f"🔄 Intentando invitación para {email}...")
                                        invite_payload = {"emails": [email], "role": role}
                                        r2 = self._post(ENDPOINTS["invite_agent"].format(account_id=self.account_id), invite_payload)
                                        if r2.status_code in (200, 201):
                                            restored_count += 1
                                            self.progress_text.emit(f"✅ Agente {email} invitado")
                                        else:
                                            self.progress_text.emit(f"❌ Error invitando agente {email}")
                                    else:
                                        self.progress_text.emit(f"❌ Error creando agente {email}: {r.status_code}")
                        else:
                            r = self._post(ENDPOINTS.get(module_key).format(account_id=self.account_id), it)
                            if r.status_code in (200, 201):
                                restored_count += 1
                    except Exception:
                        continue

                if restored_count > 0:
                    self.progress_text.emit(f"✅ {module_key}: {restored_count} items")

                imported.append(module_key)
                done_modules += 1
                self.progress_percent.emit(int(done_modules / total_modules * 100))
            # 🔹 FASE 3: Recuperación de emergencia de conversaciones
            if "conversations" in self.modules:
                self.progress_text.emit("🆘 INICIANDO RECUPERACIÓN DE EMERGENCIA")
                self.progress_text.emit("💡 Las conversaciones se recrearán sin historial completo")
                conv_result = self._restore_conversations_with_mapping(tmpdir, contact_phone_mapping)
                if conv_result:
                    imported.append("conversations")
                    self.progress_text.emit("✅ Recuperación de emergencia completada")
                else:
                    self.progress_text.emit("⚠️  Recuperación limitada de conversaciones")

            self.progress_text.emit("🎉 Restauración finalizada")
            self.progress_percent.emit(100)
            self.finished.emit(imported)

        except Exception as e:
            tb = traceback.format_exc()
            self.failed.emit(f"Error en RestoreWorker: {e}\n{tb}")

#------------------- Worker: Delete (sin conversations) ----------------
class DeleteWorker(QObject):
    progress_text = Signal(str)
    progress_percent = Signal(int)
    finished = Signal()
    failed = Signal(str)

    def __init__(self, base_url: str, account_id: str, token: str, modules: List[str], logger):
        super().__init__()
        self.base_url = (base_url or "").rstrip("/")
        self.account_id = account_id
        self.token = token
        self.modules = modules
        self.logger = logger
        self._stopped = False

        # headers (diferentes entre cloud y self-hosted)
        if "chatwoot.com" in self.base_url or "app.chatwoot" in self.base_url:
            self.headers = {
                "Authorization": f"Bearer {self.token}", 
                "Content-Type": "application/json"
            }
        else:
            self.headers = {
                "api_access_token": self.token, 
                "Content-Type": "application/json"
            }

    def stop(self):
        self._stopped = True

    def interrupted(self) -> bool:
        try:
            thr = QThread.currentThread()
            if hasattr(thr, "isInterruptionRequested") and thr.isInterruptionRequested():
                return True
        except Exception:
            pass
        return self._stopped

    def _delete(self, path: str, timeout: int = 30):
        """Realiza petición DELETE a la API"""
        url = f"{self.base_url}{path}"
        response = requests.delete(url, headers=self.headers, timeout=timeout)
        return response

    def _extract_list(self, data):
        """Detecta y devuelve una lista desde distintos formatos de Chatwoot."""
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            if "data" in data and isinstance(data["data"], list):
                return data["data"]
            if "payload" in data and isinstance(data["payload"], list):
                return data["payload"]
        return []

    def _delete_items_individually(self, module_key: str, endpoint_key: str, item_name: str):
        """Método unificado para eliminar items uno por uno"""
        results = []
        
        # Mapeo de endpoints de eliminación (si son diferentes al nombre del módulo)
        delete_endpoints = {
            "canned": "canned_responses",  # canned → canned_responses
            # Para los demás, usa el mismo nombre del módulo
            "contacts": "contacts",
            "labels": "labels"
        }
        
        try:
            # Primero: Obtener lista de todos los items
            list_path = ENDPOINTS[endpoint_key].format(account_id=self.account_id)
            self.progress_text.emit(f"📋 Obteniendo lista de {item_name}...")
            
            response = requests.get(f"{self.base_url}{list_path}", headers=self.headers, timeout=30)
            
            if response.status_code != 200:
                self.progress_text.emit(f"❌ Error obteniendo {item_name}: {response.status_code}")
                return [{'module': module_key, 'success': False, 'error': f'HTTP {response.status_code}'}]
            
            # Extraer la lista
            data = response.json()
            items = self._extract_list(data)
            
            if not items:
                self.progress_text.emit(f"ℹ️ No hay {item_name} para eliminar.")
                return [{'module': module_key, 'success': True, 'message': 'No items to delete'}]
            
            self.progress_text.emit(f"🗑️ Encontrados {len(items)} {item_name} para eliminar")
            
            # Eliminar cada uno individualmente
            for idx, item in enumerate(items, 1):
                if self.interrupted():
                    break
                    
                item_id = item.get('id')
                if not item_id:
                    continue
                    
                self.progress_text.emit(f"🧹 Eliminando {item_name} {idx}/{len(items)} (ID: {item_id})")
                
                # Usar el endpoint correcto para eliminación
                delete_module = delete_endpoints.get(module_key, module_key)
                delete_path = f"/api/v1/accounts/{self.account_id}/{delete_module}/{item_id}"
                
                delete_response = self._delete(delete_path)
                
                if delete_response.status_code in (200, 202, 204):
                    self.progress_text.emit(f"✅ {item_name.capitalize()} {item_id} eliminado")
                    results.append({
                        'module': module_key,
                        'item_id': item_id,
                        'success': True,
                        'status_code': delete_response.status_code
                    })
                else:
                    self.progress_text.emit(f"❌ Error eliminando {item_name} {item_id}: {delete_response.status_code}")
                    results.append({
                        'module': module_key, 
                        'item_id': item_id,
                        'success': False,
                        'status_code': delete_response.status_code,
                        'error': delete_response.text
                    })
                
                time.sleep(0.3)
            
            self.progress_text.emit(f"✅ Procesados {len(items)} {item_name}")
            
        except Exception as e:
            self.progress_text.emit(f"❌ Error en {item_name}: {str(e)}")
            results.append({
                'module': module_key,
                'success': False,
                'error': str(e)
            })
        
        return results    

    def _delete_module_bulk(self, module_key):
        """Eliminación para módulos que soportan bulk delete (si existe)"""
        endpoint = ENDPOINTS.get(module_key)
        if not endpoint:
            return {'module': module_key, 'success': False, 'error': 'Endpoint no definido'}
        
        try:
            path = endpoint.format(account_id=self.account_id)
            self.progress_text.emit(f"🗑️ Eliminando módulo: {module_key}")
            response = self._delete(path, timeout=60)
            
            if response.status_code in (200, 202, 204):
                self.progress_text.emit(f"✅ {module_key} eliminado correctamente.")
                return {'module': module_key, 'success': True, 'status_code': response.status_code}
            else:
                error_msg = f"❌ Error al eliminar {module_key}: {response.status_code}"
                self.progress_text.emit(error_msg)
                return {'module': module_key, 'success': False, 'status_code': response.status_code, 'error': response.text}
                
        except Exception as e:
            error_msg = f"❌ Error eliminando {module_key}: {str(e)}"
            self.progress_text.emit(error_msg)
            return {'module': module_key, 'success': False, 'error': str(e)}

    @Slot()
    def run(self):
        try:
            self.progress_text.emit("Iniciando eliminación de módulos...")
            
            if not self.modules:
                self.progress_text.emit("No hay módulos seleccionados para eliminar.")
                self.finished.emit()
                return

            total = len(self.modules)
            done = 0
            results = []

            # Módulos que SÍ se pueden eliminar individualmente
            deletable_modules = {
                "canned": "canned responses",
                "contacts": "contactos", 
                "labels": "etiquetas"
                # "inboxes" y "agents" se omiten - no se pueden eliminar fácilmente
            }

            for module_key in self.modules:
                if self.interrupted():
                    self.progress_text.emit("Eliminación cancelada por el usuario.")
                    self.finished.emit()
                    return

                self.progress_text.emit(f"Procesando módulo: {module_key}")

                # Solo procesar módulos que sabemos que se pueden eliminar
                if module_key in deletable_modules:
                    item_name = deletable_modules[module_key]
                    result = self._delete_items_individually(module_key, module_key, item_name)
                    results.extend(result)
                else:
                    # Para módulos no soportados (inboxes, agents, conversations)
                    self.progress_text.emit(f"⚠️ Eliminación no soportada para {module_key}")
                    results.append({
                        'module': module_key, 
                        'success': False, 
                        'error': 'Eliminación no soportada para este módulo'
                    })

                done += 1
                self.progress_percent.emit(int(done / total * 100))

            # Resumen final
            successful = sum(1 for r in results if isinstance(r, dict) and r.get('success'))
            failed = len([r for r in results if isinstance(r, dict) and not r.get('success')])
            
            self.progress_text.emit(f"🗑️ Eliminación finalizada: {successful} exitosos, {failed} fallidos")
            
            if failed > 0:
                failed_modules = [r.get('module', 'unknown') for r in results if isinstance(r, dict) and not r.get('success')]
                self.progress_text.emit(f"❌ Módulos con errores: {', '.join(failed_modules)}")

            self.progress_percent.emit(100)
            self.finished.emit()

        except Exception as e:
            tb = traceback.format_exc()
            error_msg = f"Error crítico en DeleteWorker: {e}\n{tb}"
            self.progress_text.emit(error_msg)
            self.failed.emit(error_msg)
    
# ---------------- UI - Pages con QStackedWidget ----------------
class PageHome(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        v = QVBoxLayout()
        v.setSpacing(18)
        title = QLabel("ChatwootMigrator")
        title.setStyleSheet("font-size:22px; font-weight:700; color:#128C7E;")
        subtitle = QLabel("Copia, restaura y elimina módulos de Chatwoot.")
        subtitle.setStyleSheet("color: #667781;")
        v.addWidget(title, alignment=Qt.AlignHCenter)
        v.addWidget(subtitle, alignment=Qt.AlignHCenter)

        btn_backup = QPushButton("🗂 Crear copia de seguridad")
        btn_restore = QPushButton("♻️ Restaurar desde backup")
        btn_delete = QPushButton("🗑️ Eliminar datos seleccionados")
        btn_quit = QPushButton("🚪 Salir")

        btn_backup.setFixedHeight(46)
        btn_restore.setFixedHeight(46)
        btn_delete.setFixedHeight(46)
        btn_quit.setFixedHeight(36)

        v.addSpacing(6)
        v.addWidget(btn_backup)
        v.addWidget(btn_restore)
        v.addWidget(btn_delete)
        v.addWidget(btn_quit)
        v.addStretch()
        self.setLayout(v)

        self.btn_backup = btn_backup
        self.btn_restore = btn_restore
        self.btn_delete = btn_delete
        self.btn_quit = btn_quit

class PageBackupConfig(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        v = QVBoxLayout()
        # Credenciales (compactas)
        creds = QGroupBox("Credenciales - Origen")
        gl = QGridLayout()
        self.url = QLineEdit()
        self.acc = QLineEdit()
        self.token = QLineEdit(); self.token.setEchoMode(QLineEdit.Password)
        gl.addWidget(QLabel("URL:"), 0, 0); gl.addWidget(self.url, 0, 1)
        gl.addWidget(QLabel("Account ID:"), 1, 0); gl.addWidget(self.acc, 1, 1)
        gl.addWidget(QLabel("API Token:"), 2, 0); gl.addWidget(self.token, 2, 1)
        creds.setLayout(gl)
        creds.setMaximumHeight(160)
        v.addWidget(creds)

        # módulos en 2 columnas
        modules_box = QGroupBox("Seleccionar módulos a incluir")
        grid = QGridLayout()
        self.checks: Dict[str, QCheckBox] = {}
        row = col = 0
        for key in MODULE_KEYS:
            # conversations visible and checked by default
            label = key.capitalize()
            if key == "conversations":
                label = "Conversaciones (incluye mensajes)"
            cb = QCheckBox(label)
            cb.setChecked(True if key != "attachments" else False)
            self.checks[key] = cb
            grid.addWidget(cb, row, col)
            col = 1 - col
            if col == 0:
                row += 1
        modules_box.setLayout(grid)
        v.addWidget(modules_box)

        # === Botones de selección rápida ===
        btn_select_all = QPushButton("Seleccionar todo")
        btn_deselect_all = QPushButton("Deseleccionar todo")

        # Conectar acciones a los checkboxes del grupo
        btn_select_all.clicked.connect(lambda: [cb.setChecked(True) for cb in self.checks.values()])
        btn_deselect_all.clicked.connect(lambda: [cb.setChecked(False) for cb in self.checks.values()])

        # Añadirlos debajo del grupo de módulos
        row_buttons = QHBoxLayout()
        row_buttons.addWidget(btn_select_all)
        row_buttons.addWidget(btn_deselect_all)
        v.addLayout(row_buttons)

        # navigation
        h = QHBoxLayout()
        self.btn_back = QPushButton("Volver")
        self.btn_next = QPushButton("Continuar")
        h.addStretch(); h.addWidget(self.btn_back); h.addWidget(self.btn_next)
        v.addLayout(h)
        self.setLayout(v)
        
class PageRestoreConfig(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        v = QVBoxLayout()
        
        # Selección archivo ZIP
        file_box = QGroupBox("Backup a restaurar")
        f_l = QHBoxLayout()
        self.filepath = QLineEdit(); self.filepath.setReadOnly(True)
        self.btn_browse = QPushButton("Seleccionar archivo .zip")
        f_l.addWidget(self.filepath); f_l.addWidget(self.btn_browse)
        file_box.setLayout(f_l)
        v.addWidget(file_box)

        # Credenciales destino
        creds = QGroupBox("Credenciales - Destino")
        gl = QGridLayout()
        self.url = QLineEdit()
        self.acc = QLineEdit()
        self.token = QLineEdit(); self.token.setEchoMode(QLineEdit.Password)
        gl.addWidget(QLabel("URL:"), 0, 0); gl.addWidget(self.url, 0, 1)
        gl.addWidget(QLabel("Account ID:"), 1, 0); gl.addWidget(self.acc, 1, 1)
        gl.addWidget(QLabel("API Token:"), 2, 0); gl.addWidget(self.token, 2, 1)
        creds.setLayout(gl)
        creds.setMaximumHeight(160)
        v.addWidget(creds)

        # Módulos a restaurar (NUEVO)
        modules_box = QGroupBox("Seleccionar módulos a restaurar")
        grid = QGridLayout()
        self.checks: Dict[str, QCheckBox] = {}
        row = col = 0
        
        # Excluir conversations ya que no se pueden restaurar
        restore_modules = MODULE_KEYS
        
        for key in restore_modules:
            label = key.capitalize()
            if key == "canned":
                label = "Canned Responses"
            cb = QCheckBox(label)
            cb.setChecked(True)  # Por defecto seleccionados
            self.checks[key] = cb
            grid.addWidget(cb, row, col)
            col = 1 - col
            if col == 0:
                row += 1
        modules_box.setLayout(grid)
        v.addWidget(modules_box)

        # Botones de selección rápida
        btn_select_all = QPushButton("Seleccionar todo")
        btn_deselect_all = QPushButton("Deseleccionar todo")
        btn_select_all.clicked.connect(lambda: [cb.setChecked(True) for cb in self.checks.values()])
        btn_deselect_all.clicked.connect(lambda: [cb.setChecked(False) for cb in self.checks.values()])

        row_buttons = QHBoxLayout()
        row_buttons.addWidget(btn_select_all)
        row_buttons.addWidget(btn_deselect_all)
        v.addLayout(row_buttons)

        # estrategia
        strat_box = QGroupBox("Estrategia en conflicto")
        self.strategy = QComboBox()
        self.strategy.addItems(["rename (agregar sufijo)", "overwrite", "skip existing"])
        s_l = QVBoxLayout(); s_l.addWidget(self.strategy); strat_box.setLayout(s_l)
        v.addWidget(strat_box)

        # navigation
        h = QHBoxLayout()
        self.btn_back = QPushButton("Volver")
        self.btn_next = QPushButton("Iniciar restauración")
        h.addStretch(); h.addWidget(self.btn_back); h.addWidget(self.btn_next)
        v.addLayout(h)
        self.setLayout(v)

class PageDeleteConfig(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        v = QVBoxLayout()
        
        # Credenciales (compactas)
        creds = QGroupBox("Credenciales - Cuenta a limpiar")
        gl = QGridLayout()
        self.url = QLineEdit()
        self.acc = QLineEdit()
        self.token = QLineEdit(); self.token.setEchoMode(QLineEdit.Password)
        gl.addWidget(QLabel("URL:"), 0, 0); gl.addWidget(self.url, 0, 1)
        gl.addWidget(QLabel("Account ID:"), 1, 0); gl.addWidget(self.acc, 1, 1)
        gl.addWidget(QLabel("API Token:"), 2, 0); gl.addWidget(self.token, 2, 1)
        creds.setLayout(gl)
        creds.setMaximumHeight(160)
        v.addWidget(creds)

        # módulos en 2 columnas
        modules_box = QGroupBox("Seleccionar módulos a ELIMINAR")
        grid = QGridLayout()
        self.checks: Dict[str, QCheckBox] = {}
        row = col = 0
        
        # Módulos que SÍ se pueden eliminar
        deletable_modules = ["canned", "contacts", "labels"]
        
        for key in MODULE_KEYS:
            label = key.capitalize()
            cb = QCheckBox(label)
            
            # Desactivar módulos que no se pueden eliminar
            if key not in deletable_modules:
                cb.setChecked(False)
                cb.setEnabled(False)
                if key == "conversations":
                    cb.setToolTip("La eliminación de conversaciones no está permitida por seguridad")
                elif key == "inboxes":
                    cb.setToolTip("Los buzones no se pueden eliminar por API")
                """ elif key == "agents":
                    cb.setToolTip("Los agentes no se pueden eliminar por API") """
            else:
                cb.setChecked(False)  # Por defecto no seleccionados para eliminación
                if key == "canned":
                    cb.setToolTip("Eliminar todas las canned responses")
                elif key == "contacts":
                    cb.setToolTip("Eliminar todos los contactos")
                elif key == "labels":
                    cb.setToolTip("Eliminar todas las etiquetas")
                elif key == "agents":
                    cb.setToolTip("Eliminar todos los agentes")
            
            self.checks[key] = cb
            grid.addWidget(cb, row, col)
            col = 1 - col
            if col == 0:
                row += 1
                
        modules_box.setLayout(grid)
        v.addWidget(modules_box)

        # === Botones de selección rápida ===
        btn_select_all = QPushButton("Seleccionar todo")
        btn_deselect_all = QPushButton("Deseleccionar todo")

        # Conectar acciones - excluyendo módulos no eliminables
        btn_select_all.clicked.connect(self._select_all_safe)
        btn_deselect_all.clicked.connect(lambda: [cb.setChecked(False) for cb in self.checks.values() if cb.isEnabled()])

        # Añadirlos debajo del grupo de módulos
        row_buttons = QHBoxLayout()
        row_buttons.addWidget(btn_select_all)
        row_buttons.addWidget(btn_deselect_all)
        v.addLayout(row_buttons)

        # Advertencia de eliminación
        warning_label = QLabel("⚠️ ADVERTENCIA: Esta acción es IRREVERSIBLE. Los datos eliminados no se pueden recuperar.")
        warning_label.setStyleSheet("color: red; font-weight: bold; padding: 10px;")
        warning_label.setWordWrap(True)
        v.addWidget(warning_label)

        # navigation
        h = QHBoxLayout()
        self.btn_back = QPushButton("Volver")
        self.btn_next = QPushButton("ELIMINAR")
        self.btn_next.setStyleSheet("QPushButton { background-color: #d32f2f; color: white; font-weight: bold; }")
        
        h.addStretch(); h.addWidget(self.btn_back); h.addWidget(self.btn_next)
        v.addLayout(h)
        self.setLayout(v)

    def _select_all_safe(self):
        """Selecciona todos los módulos que se pueden eliminar"""
        for key, cb in self.checks.items():
            if cb.isEnabled():  # Solo los habilitados
                cb.setChecked(True)

class PageProgress(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        v = QVBoxLayout()
        self.status = QLabel("Listo")
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.log = QTextEdit(); self.log.setReadOnly(True)
        self.btn_cancel = QPushButton("❌ Cancelar")
        self.btn_back = QPushButton("⬅️ Volver")
        self.btn_back.hide()
        self.btn_back.setFixedWidth(120)
        self.btn_cancel.setFixedWidth(120)
        v.addWidget(self.status)
        v.addWidget(self.progress)
        v.addWidget(self.log)
        h = QHBoxLayout(); h.addStretch();  h.addWidget(self.btn_back); h.addWidget(self.btn_cancel)
        v.addLayout(h)
        self.setLayout(v)

# ---------------- Main Window ----------------
class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        ensure_dirs()
        
        # ✅ CONFIGURAR ICONO DE LA APLICACIÓN
        icon_path = os.path.join(ROOT, "assets", "icon.ico")
        if os.path.exists(icon_path):
            self.setWindowIcon(QIcon(icon_path))
        # === Configuración base de la ventana ===
        self.setWindowTitle(APP_NAME)
        self.setFixedSize(WINDOW_WIDTH, WINDOW_HEIGHT)  # ventana fija
        self.move(QApplication.primaryScreen().availableGeometry().center() - self.rect().center())
    
        # === Efecto visual moderno sin transparencia real ===
        self.setAutoFillBackground(True)
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.Window)

        # === Inicializar hilos y logger ===
        self._thread: Optional[QThread] = None
        self._worker: Optional[QObject] = None
        self.logger = UILogger(self._append_log)

        # === Configurar interfaz y tema ===
        self._setup_ui()
        # === Barra de título personalizada (con íconos) ===
        title_bar = QFrame()
        title_bar.setObjectName("titleBar")
        title_bar.setFixedHeight(38)
        title_layout = QHBoxLayout(title_bar)
        title_layout.setContentsMargins(10, 0, 10, 0)
        title_layout.setSpacing(10)

        # Título
        self.title_label = QLabel("ChatwootMigrator")
        self.title_label.setStyleSheet("font-weight: 600; font-size: 14px; color: #1e293b;")
        self.title_label.setAlignment(Qt.AlignVCenter | Qt.AlignLeft)
        # Degradado verde tipo WhatsApp
        gradient = QLinearGradient(0, 0, 1, 0)
        gradient.setCoordinateMode(QLinearGradient.ObjectBoundingMode)
        gradient.setColorAt(0, QColor("#25D366"))
        gradient.setColorAt(1, QColor("#128C7E"))

        palette = QPalette()
        palette.setBrush(QPalette.WindowText, QBrush(gradient))
        self.title_label.setPalette(palette)
        title_layout.addWidget(self.title_label)


        # Botones del sistema con íconos
        btn_min = QPushButton()
        btn_min.setObjectName("titleButton")
        btn_min.setIcon(self.style().standardIcon(QStyle.SP_TitleBarMinButton))
        btn_min.setFixedSize(25, 25)
        btn_min.setStyleSheet("padding: 2px; margin: 0px; color: #25D366")

        btn_max = QPushButton()
        btn_max.setObjectName("titleButton")
        btn_max.setIcon(self.style().standardIcon(QStyle.SP_TitleBarMaxButton))
        btn_max.setFixedSize(25, 25)
        btn_max.setStyleSheet("padding: 2px; margin: 0px;")

        btn_close = QPushButton()
        btn_close.setObjectName("titleButton")
        btn_close.setIcon(self.style().standardIcon(QStyle.SP_TitleBarCloseButton))
        btn_close.setFixedSize(25, 25)  
        btn_close.setStyleSheet("padding: 2px; margin: 0px;")

        # Conectar eventos
        btn_min.clicked.connect(self.showMinimized)
        btn_max.clicked.connect(lambda: self.showNormal() if self.isMaximized() else self.showMaximized())
        btn_close.clicked.connect(self.close)

        # Layout
        title_layout.addWidget(self.title_label)
        title_layout.addStretch()
        title_layout.addWidget(btn_min)
        title_layout.addWidget(btn_max)
        title_layout.addWidget(btn_close)

        # Agregar barra arriba de todo
        main_layout = QVBoxLayout()
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)
        main_layout.addWidget(title_bar)
        # === Botón de modo claro/oscuro ===
        self.theme_button = QPushButton("🌙")
        self.theme_button.setToolTip("Cambiar tema")
        self.theme_button.setFixedSize(45, 45)   # más ancho/alto
        self.theme_button.setObjectName("titleButton")
        self.theme_button.setStyleSheet("font-size:16px; padding-top:2px;")
        self.theme_button.clicked.connect(self.toggle_theme)


        # Añadirlo a la barra de título (a la izquierda de los otros botones)
        title_layout.insertWidget(title_layout.count() - 3, self.theme_button)

        main_layout.addWidget(self.centralWidget())
        wrapper = QWidget()
        wrapper.setLayout(main_layout)
        self.setCentralWidget(wrapper)

        # Habilitar arrastre de ventana
        def mousePressEvent(event):
            if event.buttons() == Qt.LeftButton:
                self.dragPos = event.globalPosition().toPoint()

        def mouseMoveEvent(event):
            if event.buttons() == Qt.LeftButton:
                self.move(self.pos() + event.globalPosition().toPoint() - self.dragPos)
                self.dragPos = event.globalPosition().toPoint()

        self.mousePressEvent = mousePressEvent
        self.mouseMoveEvent = mouseMoveEvent

        self._apply_theme_and_font()
        self._current_theme = "light"

    def toggle_theme(self):
        """Alterna entre modo claro y oscuro."""
        current = getattr(self, "_current_theme", "light")

        if current == "light":
            qss_file = "style_dark.qss"
            self._current_theme = "dark"
            self.theme_button.setText("☀️")
            self.title_label.setStyleSheet("font-weight: 600; font-size: 14px;")

            # 🔹 Degradado verde brillante (modo oscuro)
            gradient = QLinearGradient(0, 0, 1, 0)
            gradient.setCoordinateMode(QLinearGradient.ObjectBoundingMode)
            gradient.setColorAt(0, QColor("#00A884"))
            gradient.setColorAt(1, QColor("#017561"))

        else:
            qss_file = "style_light.qss"
            self._current_theme = "light"
            self.theme_button.setText("🌙")
            self.title_label.setStyleSheet("font-weight: 600; font-size: 14px;")

            # 🔹 Degradado verde WhatsApp clásico (modo claro)
            gradient = QLinearGradient(0, 0, 1, 0)
            gradient.setCoordinateMode(QLinearGradient.ObjectBoundingMode)
            gradient.setColorAt(0, QColor("#25D366"))
            gradient.setColorAt(1, QColor("#128C7E"))

        # 🔹 Aplicar degradado al texto del título
        palette = QPalette()
        palette.setBrush(QPalette.WindowText, QBrush(gradient))
        self.title_label.setPalette(palette)

        # 🔹 Aplicar hoja de estilo del tema
        style_path = os.path.join(os.path.dirname(__file__), qss_file)
        if os.path.exists(style_path):
            with open(style_path, "r", encoding="utf-8") as f:
                self.setStyleSheet(f.read())


    def _setup_ui(self):
        self.stack = QStackedWidget()
        # pages
        self.page_home = PageHome()
        self.page_backup = PageBackupConfig()
        self.page_restore = PageRestoreConfig()
        self.page_delete = PageDeleteConfig()
        self.page_progress = PageProgress()

        # === Páginas principales existentes ===
        self.stack.addWidget(self.page_home)
        self.stack.addWidget(self.page_backup)
        self.stack.addWidget(self.page_restore)
        self.stack.addWidget(self.page_delete)
        self.stack.addWidget(self.page_progress)
        self.stack.setCurrentWidget(self.page_home)

        # === Barra lateral moderna ===
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar_layout = QVBoxLayout(sidebar)
        sidebar_layout.setContentsMargins(10, 10, 10, 10)
        sidebar_layout.setSpacing(10)

        # Botones de navegación con estilo moderno
        self.btn_home = QPushButton("🏠  Inicio")
        self.btn_home.setObjectName("navButton")
        self.btn_home.setCheckable(True)
        self.btn_home.setChecked(True)

        self.btn_backup = QPushButton("🗂  Backup")
        self.btn_backup.setObjectName("navButton")
        self.btn_backup.setCheckable(True)

        self.btn_restore = QPushButton("♻️  Restore")
        self.btn_restore.setObjectName("navButton")
        self.btn_restore.setCheckable(True)

        self.btn_delete = QPushButton("🗑️  Delete")
        self.btn_delete.setObjectName("navButton")
        self.btn_delete.setCheckable(True)

        self.btn_progress = QPushButton("📊  Progreso")
        self.btn_progress.setObjectName("navButton")
        self.btn_progress.setCheckable(True)

        # Vincular botones con las páginas del stack y actualizar selección visual
        self.btn_home.clicked.connect(lambda: self._switch_page(self.page_home, self.btn_home))
        self.btn_backup.clicked.connect(lambda: self._switch_page(self.page_backup, self.btn_backup))
        self.btn_restore.clicked.connect(lambda: self._switch_page(self.page_restore, self.btn_restore))
        self.btn_delete.clicked.connect(lambda: self._switch_page(self.page_delete, self.btn_delete))
        self.btn_progress.clicked.connect(lambda: self._switch_page(self.page_progress, self.btn_progress))


        # Añadir botones a la barra lateral
        sidebar_layout.addWidget(self.btn_home)
        sidebar_layout.addWidget(self.btn_backup)
        sidebar_layout.addWidget(self.btn_restore)
        sidebar_layout.addWidget(self.btn_delete)
        sidebar_layout.addWidget(self.btn_progress)
        sidebar_layout.addStretch()

        # === Layout principal: barra lateral + stack ===
        main_layout = QHBoxLayout()
        main_layout.addWidget(sidebar, 1)   # ancho pequeño para el menú
        main_layout.addWidget(self.stack, 5)  # área principal grande

        central_widget = QWidget()
        central_widget.setLayout(main_layout)
        self.setCentralWidget(central_widget)

        # connections: home
        self.page_home.btn_backup.clicked.connect(lambda: self.stack.setCurrentWidget(self.page_backup))
        self.page_home.btn_restore.clicked.connect(lambda: self.stack.setCurrentWidget(self.page_restore))
        self.page_home.btn_delete.clicked.connect(lambda: self.stack.setCurrentWidget(self.page_delete))
        self.page_home.btn_quit.clicked.connect(self.close)

        # backup page nav
        self.page_backup.btn_back.clicked.connect(lambda: self.stack.setCurrentWidget(self.page_home))
        self.page_backup.btn_next.clicked.connect(self._backup_start_flow)
        
        # delete page nav
        self.page_delete.btn_back.clicked.connect(lambda: self.stack.setCurrentWidget(self.page_home))
        self.page_delete.btn_next.clicked.connect(self._delete_start_flow)

        # restore page nav
        self.page_restore.btn_back.clicked.connect(lambda: self.stack.setCurrentWidget(self.page_home))
        self.page_restore.btn_browse.clicked.connect(self._browse_zip)
        self.page_restore.btn_next.clicked.connect(self._restore_start_flow)

        # progress page controls
        self.page_progress.btn_back.clicked.connect(lambda: self.stack.setCurrentWidget(self.page_home))
        #self.page_restore.btn_back.clicked.connect(lambda: self.stack.setCurrentWidget(self.page_home))
        self.page_progress.btn_cancel.clicked.connect(self._cancel_current_task)

        # ensure default states
        # conversations should be included in backup but disabled for restore later (restore page will read zip)
        # nothing else to init
    
    def _switch_page(self, page_widget, clicked_button):
        """Cambia la página activa y marca solo el botón actual."""
        self.stack.setCurrentWidget(page_widget)

        # Desmarcar todos los botones primero
        buttons = [self.btn_home, self.btn_backup, self.btn_restore, self.btn_delete,self.btn_progress]
        for btn in buttons:
            btn.setChecked(False)

        # Marcar solo el clicado
        clicked_button.setChecked(True)


    def _apply_theme_and_font(self):
        # Cargar fuente Inter si existe
        inter_ttf = os.path.join(RES_DIR, "Inter-Regular.ttf")
        if os.path.exists(inter_ttf):
            try:
                QFontDatabase.addApplicationFont(inter_ttf)
                self.setFont(QFont("Inter", 11))
            except Exception:
                pass

        # Intentar cargar tema claro desde style.qss
        style_path = os.path.join(ROOT, "style_light.qss")
        if os.path.exists(style_path):
            try:
                with open(style_path, "r", encoding="utf-8") as f:
                    self.setStyleSheet(f.read())
                print("Tema claro aplicado correctamente ✅")
            except Exception as e:
                print(f"No se pudo aplicar style.qss: {e}")
        else:
            # Fallback al tema oscuro clásico
            self.setStyleSheet("""
                QWidget { background: qlineargradient(x1:0,y1:0,x2:0,y2:1, stop:0 #0f1113, stop:1 #0b0c0e); color: #e6eef8; font-size: 13px; }
                QGroupBox { border: 1px solid rgba(255,255,255,0.04); border-radius: 10px; padding: 8px; margin-top: 6px; background: rgba(255,255,255,0.02); }
                QLabel { color: #dfe9ff; }
                QLineEdit { background: rgba(255,255,255,0.02); border: 1px solid rgba(255,255,255,0.03); border-radius: 6px; padding: 6px; color: #eef; }
                QPushButton { background: rgba(255,255,255,0.02); border: 1px solid rgba(255,255,255,0.04); border-radius: 8px; padding: 8px 12px; color: #eaf2ff; }
                QPushButton:hover { background: rgba(255,255,255,0.03); border-color: rgba(0,120,255,0.28); }
                QProgressBar { background: rgba(255,255,255,0.02); border: 1px solid rgba(255,255,255,0.03); border-radius: 8px; text-align: center; color: #eef; }
                QProgressBar::chunk { background-color: qlineargradient(x1:0,y1:0,x2:1,y2:0, stop:0 #0078ff, stop:1 #00c0ff); border-radius: 8px; }
                QTextEdit { background: rgba(255,255,255,0.02); border: 1px solid rgba(255,255,255,0.03); border-radius: 8px; color: #eef; }
                QCheckBox { padding: 6px; color: #e6eef8; }
            """)


    def _append_log(self, text: str):
        try:
            self.page_progress.log.append(text)
        except Exception:
            pass

    # ---------------- Flow: Backup ----------------
    def _validate_credentials(self, *, url: str, account_id: str, token: str, origin_label: str) -> bool:
        """Validates minimal requirements for Chatwoot endpoint credentials."""
        if not url or not account_id or not token:
            QMessageBox.warning(
                self,
                f"Faltan credenciales ({origin_label})",
                "Completa URL, Account ID y API Token."
            )
            return False
        if not (url.startswith("http://") or url.startswith("https://")):
            QMessageBox.warning(
                self,
                f"URL inválida ({origin_label})",
                "La URL debe comenzar con http:// o https://"
            )
            return False
        if any(ch in url for ch in (",", " ")):
            QMessageBox.warning(
                self,
                f"URL inválida ({origin_label})",
                "La URL contiene caracteres no válidos (coma / espacios)."
            )
            return False
        
        # ✅ NUEVA VALIDACIÓN: Verificar conexión a API de Chatwoot
        try:
            # Usar endpoint básico que siempre existe
            test_url = f"{url.rstrip('/')}/api/v1/accounts/{account_id}"
            headers = {}
            
            if "chatwoot.com" in url or "app.chatwoot" in url:
                headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
            else:
                headers = {"api_access_token": token, "Accept": "application/json"}
            
            self.logger.info(f"Validando credenciales en: {test_url}")
            response = requests.get(test_url, headers=headers, timeout=10)
            
            if response.status_code == 401:
                QMessageBox.warning(
                    self,
                    f"Credenciales inválidas ({origin_label})",
                    "El API Token o Account ID son incorrectos."
                )
                return False
            elif response.status_code == 404:
                QMessageBox.warning(
                    self,
                    f"Cuenta no encontrada ({origin_label})",
                    f"La cuenta {account_id} no existe en este servidor."
                )
                return False
            elif response.status_code != 200:
                QMessageBox.warning(
                    self,
                    f"Error del servidor ({origin_label})",
                    f"El servidor respondió con error: {response.status_code}\n\n"
                    f"Verifica:\n"
                    f"• Que la URL sea correcta\n"
                    f"• Que el servidor Chatwoot esté funcionando\n"
                    f"• Que tengas permisos de API"
                )
                return False
                
            # Verificar que la respuesta tenga formato Chatwoot
            try:
                data = response.json()
                if isinstance(data, dict) and 'id' in data and 'name' in data:
                    self.logger.info(f"✅ Validación exitosa - Cuenta: {data.get('name')}")
                else:
                    self.logger.warning("Respuesta inesperada del servidor")
            except:
                QMessageBox.warning(
                    self,
                    f"Respuesta inválida ({origin_label})",
                    "El servidor no respondió en formato JSON esperado.\n"
                    "¿Estás seguro de que es un servidor Chatwoot?"
                )
                return False
                
        except requests.exceptions.ConnectionError:
            QMessageBox.warning(
                self,
                f"Error de conexión ({origin_label})",
                "No se pudo conectar al servidor.\n\n"
                "Verifica:\n"
                "• Que la URL sea correcta\n" 
                "• Que el servidor esté en línea\n"
                "• Tu conexión a internet"
            )
            return False
        except requests.exceptions.Timeout:
            QMessageBox.warning(
                self,
                f"Timeout de conexión ({origin_label})",
                "El servidor no respondió a tiempo.\n\n"
                "Intenta nuevamente o verifica la conectividad."
            )
            return False
        except Exception as e:
            QMessageBox.warning(
                self,
                f"Error de validación ({origin_label})",
                f"No se pudo validar la conexión:\n{str(e)}"
            )
            return False
        
        return True
    
    def _backup_start_flow(self):
        url = self.page_backup.url.text().strip()
        acc = self.page_backup.acc.text().strip()
        token = self.page_backup.token.text().strip()
        if not self._validate_credentials(url=url, account_id=acc, token=token, origin_label="origen"):
            return

        # gather modules
        modules_sel = {k: cb.isChecked() for k, cb in self.page_backup.checks.items()}
        # always ensure conversations included? we honor user's check
        # ask where save
        default_name = f"chatwoot_backup_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}.zip"
        out_file, _ = QFileDialog.getSaveFileName(self, "Guardar copia de seguridad", default_name, "Archivo ZIP (*.zip)")
        if not out_file:
            return

        # switch to progress page
        self.page_progress.progress.setValue(0)
        self.page_progress.log.clear()
        self.stack.setCurrentWidget(self.page_progress)
        self.page_progress.status.setText("Iniciando backup...")
        self.logger.info(f"Iniciando backup desde {url} (account {acc})")
        self.page_progress.log.append("Preparando backup...")

        # start worker in thread
        try:
            self._thread = QThread()
            self._worker = BackupWorker(url, acc, token, modules_sel, out_file, max_conversations=MAX_CONVERSATIONS)
            self._worker.moveToThread(self._thread)

            # connect signals
            self._thread.started.connect(self._worker.run)
            self._worker.progress_text.connect(self._on_worker_progress_text)
            self._worker.progress_percent.connect(self._on_worker_progress_percent)
            self._worker.finished.connect(self._on_backup_finished)
            self._worker.failed.connect(self._on_worker_failed)

            # cleanup
            self._worker.finished.connect(self._thread.quit)
            self._worker.failed.connect(self._thread.quit)
            self._worker.finished.connect(self._worker.deleteLater)
            self._worker.failed.connect(self._worker.deleteLater)
            self._thread.finished.connect(self._thread.deleteLater)

            # disable navigation while running
            self.page_backup.btn_next.setEnabled(False)
            self.page_progress.btn_cancel.setEnabled(True)

            self._thread.start()
        except Exception as e:
            tb = traceback.format_exc()
            self.logger.info(f"Error iniciando worker: {e}\n{tb}")
            QMessageBox.critical(self, "Error", f"No pude iniciar el proceso:\n{e}")

    @Slot(str)
    def _on_worker_progress_text(self, msg: str):
        self.page_progress.log.append(msg)
        self.logger.info(msg)

    @Slot(int)
    def _on_worker_progress_percent(self, v: int):
        self.page_progress.progress.setValue(v)

    @Slot(str)
    def _on_backup_finished(self, out_path: str):
        self.page_progress.log.append(f"Backup finalizado: {out_path}")
        self.logger.info(f"Backup finalizado: {out_path}")
        # Mostrar diálogo luego, en main thread, pequeño delay para evitar repaint issues
        QTimer.singleShot(50, lambda: QMessageBox.information(self, "Backup finalizado", f"Backup guardado en:\n{out_path}"))
        # reset UI
        self.page_backup.btn_next.setEnabled(True)
        self.page_progress.btn_cancel.setEnabled(False)
        # volver a Home
        self.stack.setCurrentWidget(self.page_home)

    @Slot(str)
    def _on_worker_failed(self, msg: str):
        self.page_progress.log.append(f"ERROR: {msg}")
        self.logger.info(f"ERROR: {msg}")
        QTimer.singleShot(50, lambda: QMessageBox.critical(self, "Error durante operación", msg))
        self.page_backup.btn_next.setEnabled(True)
        self.page_progress.btn_cancel.setEnabled(False)
        self.stack.setCurrentWidget(self.page_home)

    def _cancel_current_task(self):
        """Cancela cualquier tarea en ejecución (backup, restore, delete)"""
        try:
            # Detener cualquier tipo de worker
            if hasattr(self, '_worker') and self._worker:
                if hasattr(self._worker, 'stop'):
                    self._worker.stop()
            
            # Interrumpir el thread
            if hasattr(self, '_thread') and self._thread:
                try:
                    self._thread.requestInterruption()
                    self._thread.quit()
                except Exception:
                    pass
            
            self.page_progress.log.append("Cancelado por el usuario.")
            self.logger.info("Cancelado por el usuario.")
            
            # Pequeño delay para que el worker detecte la cancelación
            QTimer.singleShot(200, lambda: self.stack.setCurrentWidget(self.page_home))
        except Exception as e:
            self.logger.info(f"Error durante cancelación: {e}")
    # ---------------- Flow: Delete ----------------
    
    def _delete_start_flow(self):
        url = self.page_delete.url.text().strip()
        acc = self.page_delete.acc.text().strip()
        token = self.page_delete.token.text().strip()
        if not self._validate_credentials(url=url, account_id=acc, token=token, origin_label="eliminación"):
            return

        # gather modules to delete
        modules_sel = {k: cb.isChecked() for k, cb in self.page_delete.checks.items()}
        modules_to_delete = [k for k, v in modules_sel.items() if v]
        
        if not modules_to_delete:
            QMessageBox.warning(self, "Sin módulos", "Selecciona al menos un módulo para eliminar.")
            return

        # confirm deletion (DESTRUCTIVE OPERATION)
        reply = QMessageBox.question(
            self, 
            "Confirmar eliminación", 
            f"¿Estás seguro de que quieres eliminar {len(modules_to_delete)} módulos?\n\n"
            f"Módulos: {', '.join(modules_to_delete)}\n\n"
            f"Esta acción es IRREVERSIBLE.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No
        )
        if reply != QMessageBox.Yes:
            return

        # switch to progress page
        self.page_progress.progress.setValue(0)
        self.page_progress.log.clear()
        self.stack.setCurrentWidget(self.page_progress)
        self.page_progress.status.setText("Iniciando eliminación...")
        self.logger.info(f"Iniciando eliminación desde {url} (account {acc})")
        self.page_progress.log.append("Preparando eliminación...")

        # start worker in thread
        try:
            self._thread = QThread()
            self._worker = DeleteWorker(url, acc, token, modules_to_delete, self.logger)
            self._worker.moveToThread(self._thread)

            # connect signals
            self._thread.started.connect(self._worker.run)
            self._worker.progress_text.connect(self._on_worker_progress_text)
            self._worker.progress_percent.connect(self._on_worker_progress_percent)
            self._worker.finished.connect(self._on_delete_finished)
            self._worker.failed.connect(self._on_worker_failed)

            # cleanup
            self._worker.finished.connect(self._thread.quit)
            self._worker.failed.connect(self._thread.quit)
            self._worker.finished.connect(self._worker.deleteLater)
            self._worker.failed.connect(self._worker.deleteLater)
            self._thread.finished.connect(self._thread.deleteLater)

            # disable navigation while running
            self.page_delete.btn_next.setEnabled(False)
            self.page_progress.btn_cancel.setEnabled(True)

            self._thread.start()
        except Exception as e:
            tb = traceback.format_exc()
            self.logger.info(f"Error iniciando worker de eliminación: {e}\n{tb}")
            QMessageBox.critical(self, "Error", f"No pude iniciar el proceso de eliminación:\n{e}")

    @Slot(str)
    def _on_worker_progress_text(self, msg: str):
        self.page_progress.log.append(msg)
        self.logger.info(msg)

    @Slot(int)
    def _on_worker_progress_percent(self, v: int):
        self.page_progress.progress.setValue(v)

    @Slot()
    def _on_delete_finished(self):
        self.page_progress.log.append("Eliminación finalizada.")
        self.logger.info("Eliminación finalizada.")
        # Mostrar diálogo de confirmación
        QTimer.singleShot(50, lambda: QMessageBox.information(self, "Eliminación finalizada", "La eliminación de módulos se completó."))
        # reset UI
        self.page_delete.btn_back.setEnabled(True)
        self.page_progress.btn_cancel.setEnabled(True)
        self.page_progress.btn_cancel.hide()
        self.page_progress.btn_back.show()
        self.page_delete.btn_next.setEnabled(True)
        
        # volver a Home
        #self.stack.setCurrentWidget(self.page_home)

    @Slot(str)
    def _on_worker_failed(self, msg: str):
        self.page_progress.log.append(f"ERROR: {msg}")
        self.logger.info(f"ERROR: {msg}")
        QTimer.singleShot(50, lambda: QMessageBox.critical(self, "Error durante eliminación", msg))
        
        self.page_delete.btn_back.setEnabled(True)
        self.page_progress.btn_cancel.setEnabled(True)
        self.page_progress.btn_cancel.hide()
        self.page_progress.btn_back.show()
        self.page_delete.btn_next.setEnabled(True)
        
        #self.stack.setCurrentWidget(self.page_home)
    
    # ---------------- Flow: Restore ----------------
    def _browse_zip(self):
        p, _ = QFileDialog.getOpenFileName(self, "Seleccionar backup (.zip)", "", "ZIP files (*.zip)")
        if p:
            self.page_restore.filepath.setText(p)

    def _restore_start_flow(self):
        zip_path = self.page_restore.filepath.text().strip()
        url = self.page_restore.url.text().strip()
        acc = self.page_restore.acc.text().strip()
        token = self.page_restore.token.text().strip()
        strat = self.page_restore.strategy.currentText().split()[0]

        if not zip_path or not os.path.exists(zip_path):
            QMessageBox.warning(self, "Archivo faltante", "Selecciona un archivo ZIP válido.")
            return
        if not self._validate_credentials(url=url, account_id=acc, token=token, origin_label="destino"):
            return

        # ✅ NUEVO: Usar módulos seleccionados por el usuario
        modules_to_restore = [k for k, cb in self.page_restore.checks.items() if cb.isChecked()]
        
        if not modules_to_restore:
            QMessageBox.warning(self, "Sin módulos", "Selecciona al menos un módulo para restaurar.")
            return

        # switch to progress
        self.page_progress.progress.setValue(0)
        self.page_progress.log.clear()
        self.stack.setCurrentWidget(self.page_progress)
        self.page_progress.log.append("Iniciando restauración...")
        self.logger.info(f"Iniciando restauración hacia {url} (account {acc})")
        self.page_progress.log.append(f"Módulos a restaurar: {', '.join(modules_to_restore)}")

        # start restore worker
        try:
            self._thread = QThread()
            self._worker = RestoreWorker(url, acc, token, zip_path, modules_to_restore, strategy=strat)
        
            self._worker.moveToThread(self._thread)

            self._thread.started.connect(self._worker.run)
            self._worker.progress_text.connect(self._on_worker_progress_text)
            self._worker.progress_percent.connect(self._on_worker_progress_percent)
            self._worker.finished.connect(self._on_restore_finished)
            self._worker.failed.connect(self._on_worker_failed)

            # cleanup
            self._worker.finished.connect(self._thread.quit)
            self._worker.failed.connect(self._thread.quit)
            self._worker.finished.connect(self._worker.deleteLater)
            self._worker.failed.connect(self._worker.deleteLater)
            self._thread.finished.connect(self._thread.deleteLater)

            self.page_restore.btn_next.setEnabled(False)
            self.page_progress.btn_cancel.setEnabled(True)

            self._thread.start()
        except Exception as e:
            tb = traceback.format_exc()
            self.logger.info(f"Error iniciando restore worker: {e}\n{tb}")
            QMessageBox.critical(self, "Error", f"No pude iniciar restauración:\n{e}")

    @Slot(list)
    def _on_restore_finished(self, imported: List[str]):
        self.page_progress.log.append(f"Restauración finalizada. Importados: {imported}")
        self.logger.info(f"Restauración finalizada. Importados: {imported}")
        QTimer.singleShot(50, lambda: QMessageBox.information(self, "Restauración finalizada", f"Módulos importados: {imported}"))
        self.page_restore.btn_next.setEnabled(True)
        self.page_progress.btn_cancel.setEnabled(True)
        self.page_progress.btn_cancel.hide()
        self.page_progress.btn_back.show()
                
        #self.stack.setCurrentWidget(self.page_home)

    @Slot(str)
    def _on_worker_failed(self, msg: str):
        # shared handler used by both workers
        self.page_progress.log.append(f"ERROR: {msg}")
        self.logger.info(f"ERROR: {msg}")
        QTimer.singleShot(50, lambda: QMessageBox.critical(self, "Error durante operación", msg))
        self.page_progress.btn_cancel.setEnabled(False)
        self.page_progress.btn_back.setEnabled(True)
        self.page_backup.btn_next.setEnabled(True)
        self.page_restore.btn_next.setEnabled(True)
        self.stack.setCurrentWidget(self.page_home)

# ---------------- Main ----------------
def main():
    app = QApplication(sys.argv)

    # ✅ ICONO PARA LA APP (barra de tareas)
    icon_path = os.path.join(os.path.dirname(__file__), "assets", "icon.ico")
    if os.path.exists(icon_path):
        app.setWindowIcon(QIcon(icon_path))

    # Cargar el tema Glass
    style_path = os.path.join(os.path.dirname(__file__), "style.qss")
    if os.path.exists(style_path):
        with open(style_path, "r", encoding="utf-8") as f:
            app.setStyleSheet(f.read())
    w = MainWindow()
    w.show()
    sys.exit(app.exec())

if __name__ == "__main__":
    main()
