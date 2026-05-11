import os
import logging
import time
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import requests
import schedule
from rich.console import Console
from rich.panel import Panel
from rich.progress import BarColumn, Progress, TextColumn, TimeElapsedColumn
from rich.table import Table

class Config:
    ORDERS_FILE_PATH = os.getenv("ORDERS_FILE_PATH", "orders.json")
    SLACK_WEBHOOK_URL = os.getenv("SLACK_WEBHOOK_URL", "https://dummy.slack.com/webhook")
    DASHBOARD_URL = os.getenv("DASHBOARD_URL", "https://github.com/hwanhuioh/GDC-Data-Integrity-Monitor.git")
    
    VALID_WAREHOUSE_CODES = {f"WH-{i:03d}" for i in range(1, 6)}
    
    MONITORING_INTERVAL_SECONDS = int(os.getenv("MONITORING_INTERVAL_SECONDS", 30))
    REQUEST_TIMEOUT_SECONDS = int(os.getenv("REQUEST_TIMEOUT_SECONDS", 5))
    PRICE_ANOMALY_THRESHOLD = int(os.getenv("PRICE_ANOMALY_THRESHOLD", 10000))
    TOTAL_PRICE_ANOMALY_THRESHOLD = int(os.getenv("TOTAL_PRICE_ANOMALY_THRESHOLD", 50000))

@dataclass
class ValidationResult:
    total: int
    normal: int
    error: int
    error_reports: list[tuple[str, str]]

class OrderDataClient:
    def __init__(self, orders_file_path: str, logger: logging.Logger) -> None:
        self.orders_file_path = Path(orders_file_path)
        self.logger = logger

    def fetch_orders(self) -> list[dict[str, Any]]:
        if not self.orders_file_path.exists():
            raise FileNotFoundError(f"주문 파일이 없습니다: {self.orders_file_path}")
        with self.orders_file_path.open("r", encoding="utf-8") as file:
            data = json.load(file)
        if not isinstance(data, list):
            raise ValueError("주문 파일 형식 오류: 주문 목록(list)이어야 합니다.")
        return data

class OrderValidator:
    @staticmethod
    def parse_date(value: Any) -> datetime | None:
        if not isinstance(value, str):
            return None
        try:
            return datetime.strptime(value, "%Y-%m-%d")
        except ValueError:
            return None

    def validate_order(self, order: dict[str, Any]) -> list[str]:
        reasons: list[str] = []
        order_date = order.get("order_date")
        delivery_date = order.get("delivery_date")
        quantity = order.get("quantity")
        warehouse_code = order.get("warehouse_code")
        unit_price = order.get("unit_price", 0)

        parsed_order_date = self.parse_date(order_date)
        parsed_delivery_date = self.parse_date(delivery_date)
        if parsed_order_date is None or parsed_delivery_date is None:
            reasons.append("날짜 형식 오류")
        elif parsed_delivery_date < parsed_order_date:
            reasons.append("delivery_date 역전 (주문일 이전 배송)")

        if not isinstance(quantity, int) or quantity <= 0:
            reasons.append("quantity 수량 오류 (0 이하 또는 문자)")
        if warehouse_code not in Config.VALID_WAREHOUSE_CODES:
            reasons.append(f"warehouse_code 규격 외 (허용값: WH-001~005)")

        if isinstance(unit_price, (int, float)) and unit_price > Config.PRICE_ANOMALY_THRESHOLD:
            reasons.append(f"unit_price 단가 이상 (기준: {Config.PRICE_ANOMALY_THRESHOLD} 초과)")
            
        total_price = unit_price * quantity if isinstance(quantity, int) and quantity > 0 else 0
        if total_price > Config.TOTAL_PRICE_ANOMALY_THRESHOLD:
            reasons.append(f"총 주문금액 이상 (총액: {total_price} > 기준: {Config.TOTAL_PRICE_ANOMALY_THRESHOLD})")

        return reasons

class SlackNotifier:
    def __init__(self, webhook_url: str, dashboard_url: str, logger: logging.Logger) -> None:
        self.webhook_url = webhook_url
        self.dashboard_url = dashboard_url
        self.logger = logger
        self.executor = ThreadPoolExecutor(max_workers=5)

    def send_error_alert(self, order_id: str, reason_text: str) -> None:
        self.executor.submit(self._post_to_slack, order_id, reason_text)

    def _post_to_slack(self, order_id: str, reason_text: str) -> None:
        payload = {
            "text": f"🚨 GDC Critical Error | 주문번호: {order_id}",
            "attachments": [{
                "color": "#D00000",
                "blocks": [
                    {"type": "header", "text": {"type": "plain_text", "text": "🚨 GDC Data Alert", "emoji": True}},
                    {"type": "section", "text": {"type": "mrkdwn", "text": f"*주문번호*\n`{order_id}`"}},
                    {"type": "section", "text": {"type": "mrkdwn", "text": f"*탐지 내용*\n{reason_text}"}},
                    {"type": "actions", "elements": [{"type": "button", "text": {"type": "plain_text", "text": "대시보드 확인"}, "url": self.dashboard_url}]}
                ]
            }]
        }
        try:
            response = requests.post(self.webhook_url, json=payload, timeout=Config.REQUEST_TIMEOUT_SECONDS)
            response.raise_for_status()
        except requests.RequestException as exc:
            self.logger.error("슬랙 백그라운드 전송 실패 | %s", exc)
            
    def shutdown(self) -> None:
        self.executor.shutdown(wait=True)

class DashboardRenderer:
    def __init__(self, console: Console) -> None:
        self.console = console

    def render_title(self) -> None:
        self.console.print(Panel.fit("[bold cyan]GDC Data Integrity Dashboard[/bold cyan]", border_style="bright_blue"))

    def validate_with_progress(self, orders: list[dict[str, Any]], validator: OrderValidator, notifier: SlackNotifier, logger: logging.Logger) -> ValidationResult:
        normal_count, error_count = 0, 0
        error_reports: list[tuple[str, str]] = []

        with Progress(TextColumn("[bold blue]{task.description}"), BarColumn(bar_width=40), TextColumn("[progress.percentage]{task.percentage:>3.0f}%"), TextColumn("({task.completed}/{task.total})"), TimeElapsedColumn(), console=self.console) as progress:
            task_id = progress.add_task("데이터 무결성 검증 중...", total=len(orders))
            for order in orders:
                order_id = str(order.get("order_id", "UNKNOWN"))
                reasons = validator.validate_order(order)
                
                if reasons:
                    reason_text = ", ".join(reasons)
                    error_reports.append((order_id, reason_text))
                    logger.warning("이상 탐지 | %s | %s", order_id, reason_text)
                    notifier.send_error_alert(order_id, reason_text)
                    error_count += 1
                else:
                    normal_count += 1
                
                time.sleep(0.01)
                progress.advance(task_id)

        return ValidationResult(len(orders), normal_count, error_count, error_reports)

    def render_summary(self, result: ValidationResult) -> None:
        table = Table(title="검증 결과 요약", show_header=True, header_style="bold magenta")
        table.add_column("항목", style="cyan")
        table.add_column("건수", style="bold", justify="right")
        table.add_row("신규 데이터 스캔", str(result.total))
        table.add_row("정상 통과", f"[green]{result.normal}[/green]")
        table.add_row("이상 탐지", f"[red]{result.error}[/red]")
        self.console.print(table)

    def render_errors(self, error_reports: list[tuple[str, str]]) -> None:
        if not error_reports:
            return
        table = Table(title="이상 데이터 상세 내역", show_header=True, header_style="bold red")
        table.add_column("주문번호", style="red")
        table.add_column("사유", style="red")
        for order_id, reason_text in error_reports:
            table.add_row(order_id, reason_text)
        self.console.print(table)

class MonitoringService:
    def __init__(self) -> None:
        self.console = Console()
        self.logger = self._setup_logger()
        self.data_client = OrderDataClient(Config.ORDERS_FILE_PATH, self.logger)
        self.validator = OrderValidator()
        self.notifier = SlackNotifier(Config.SLACK_WEBHOOK_URL, Config.DASHBOARD_URL, self.logger)
        self.renderer = DashboardRenderer(self.console)
        
        self.processed_order_ids = set()

    def _setup_logger(self) -> logging.Logger:
        logger = logging.getLogger("gdc_monitor")
        logger.setLevel(logging.INFO)
        if not logger.handlers:
            handler = logging.FileHandler("system.log", encoding="utf-8")
            handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(message)s"))
            logger.addHandler(handler)
        return logger

    def run_cycle(self) -> None:
        try:
            all_orders = self.data_client.fetch_orders()
            
            new_orders = [
                order for order in all_orders 
                if str(order.get("order_id", "UNKNOWN")) not in self.processed_order_ids
            ]

            if not new_orders:
                self.logger.info("신규 데이터 없음 (대기 중...)")
                return

            self.renderer.render_title()
            result = self.renderer.validate_with_progress(new_orders, self.validator, self.notifier, self.logger)
            self.renderer.render_summary(result)
            self.renderer.render_errors(result.error_reports)
            self.logger.info("Cycle 완결 | 신규 검증 건수: %s, 정상: %s, 에러: %s", result.total, result.normal, result.error)

            for order in new_orders:
                self.processed_order_ids.add(str(order.get("order_id", "UNKNOWN")))

        except Exception as exc:
            self.console.print(f"[yellow]시스템 알림: {exc}[/yellow]")

    def start(self) -> None:
        self.console.print(f"[bold]모니터링 데몬 활성화:[/bold] {Config.MONITORING_INTERVAL_SECONDS}초 주기")
        self.run_cycle()
        schedule.every(Config.MONITORING_INTERVAL_SECONDS).seconds.do(self.run_cycle)
        while True:
            schedule.run_pending()
            time.sleep(1)

if __name__ == "__main__":
    service = MonitoringService()
    try:
        service.start()
    except KeyboardInterrupt:
        print("\n모니터링을 안전하게 종료합니다.")
        service.notifier.shutdown()