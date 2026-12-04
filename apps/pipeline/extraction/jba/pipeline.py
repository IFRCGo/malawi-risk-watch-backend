import io
import logging
import re
import socket
import zipfile
from contextlib import contextmanager
from datetime import UTC, date, datetime
from typing import IO

import paramiko
import polars as pl
from django.conf import settings
from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone

from apps.admin_areas.models import AdminArea
from apps.pipeline.cog import convert_to_cog_bytes_from_bytes
from apps.pipeline.models import FloodForecastFile, FloodForecastImpact, IngestionStatus, JbaIngestionRun

logger = logging.getLogger(__name__)

# Without these, a JBA server that stops responding hangs the task until Celery's hard time limit
# kills the worker process, which skips the task's error handling and leaves the run RUNNING.
SFTP_CONNECT_TIMEOUT = 30  # TCP connect, seconds
SFTP_HANDSHAKE_TIMEOUT = 30  # SSH banner, key exchange and auth, seconds each
SFTP_IO_TIMEOUT = 120  # longest wait for any single SFTP reply (listdir, read chunk), seconds


class JBAPipeline:
    def __init__(self, jba_ingestion_run: JbaIngestionRun):
        self.jba_ingestion_run = jba_ingestion_run
        self._csv_file: tuple[str, bytes] | None = None

    tiff_file_pattern = re.compile(
        r"^for_mwi_ts_"
        r"fe(?P<forecast_target>\d{8})T0000Z_"
        r"rd(?P<forecast_issue>\d{8})T0000Z_"
        r"ensAgreement_band05\.tif$",
    )

    csv_file_pattern = re.compile(
        r"for_mwi_ts_rd(?P<issue_date>\d{8})T\d{4}Z_population_impacts\.csv\.zip$",
    )

    @contextmanager
    def connect_sftp_client(self, sftp_url: str, sftp_port: int):
        transport = None
        sftp = None
        try:
            sock = socket.create_connection((sftp_url, sftp_port), timeout=SFTP_CONNECT_TIMEOUT)
            transport = paramiko.Transport(sock)
            transport.banner_timeout = SFTP_HANDSHAKE_TIMEOUT
            transport.handshake_timeout = SFTP_HANDSHAKE_TIMEOUT
            transport.auth_timeout = SFTP_HANDSHAKE_TIMEOUT
            transport.connect(
                username=settings.JBA_SFTP_USERNAME,
                password=settings.JBA_SFTP_PASSWORD,
            )
            sftp = paramiko.SFTPClient.from_transport(transport)
            if sftp is None:
                raise RuntimeError("Failed to create SFTP client")
            # Every SFTP request waits on this channel, so a stalled server raises socket.timeout.
            channel = sftp.get_channel()
            if channel is not None:
                channel.settimeout(SFTP_IO_TIMEOUT)

            yield sftp

        except paramiko.AuthenticationException:
            logger.error("Authentication failed")
            raise
        except paramiko.SSHException as e:
            logger.error("SFTP connection failed: %s", e)
            raise
        except Exception as e:
            logger.error("Unexpected error: %s", e)
            raise
        finally:
            if sftp:
                sftp.close()
            if transport:
                transport.close()

    def _build_impacts(
        self,
        agg_df: pl.DataFrame,
        issue_date: date,
        forecast_file_hash_map: dict,
        admin_areas: dict,
    ) -> list[FloodForecastImpact]:
        impacts = []

        for row in agg_df.iter_rows(named=True):
            admin_area = admin_areas.get(row["admin_code"])
            if not admin_area:
                raise ValueError(
                    f"AdminArea not found for code: {row['admin_code']} (Issue Date: {issue_date})",
                )

            forecast_file = forecast_file_hash_map.get(row["target_date"])
            if not forecast_file:
                raise ValueError(f"Forecast file not found for date: {row['target_date']}")

            impacts.append(
                FloodForecastImpact(
                    forecast_file=forecast_file,
                    admin_area=admin_area,
                    forecast_issue_date=issue_date,
                    forecast_target_date=row["target_date"],
                    band_5_mean=row["band_5_mean"],
                    band_5_median=row["band_5_median"],
                    band_5_p75=row["band_5_p75"],
                    band_5_p90=row["band_5_p90"],
                    band_5_max=row["band_5_max"],
                    ensembles_nonzero_count=row["ensembles_nonzero_count"],
                ),
            )

        return impacts

    def _parse_csv(self, csv_file: IO[bytes]) -> pl.DataFrame:
        csv_bytes = csv_file.read()
        text_stream = io.TextIOWrapper(io.BytesIO(csv_bytes), encoding="utf-8")

        header1 = next(text_stream).strip().split(",")
        header2 = next(text_stream).strip().split(",")

        if len(header1) != len(header2):
            raise ValueError(
                f"Header row length mismatch: {len(header1)} vs {len(header2)}",
            )

        columns = []
        for h1, h2 in zip(header1, header2, strict=True):
            head1, head2 = h1.strip(), h2.strip()
            columns.append(head1 if not head2 else f"{head1}__{head2}")

        df = pl.read_csv(
            io.BytesIO(csv_bytes),
            skip_rows=2,
            has_header=False,
            new_columns=columns,
        )

        band5_cols = [c for c in df.columns if c.startswith("band_5__")]
        long_df = df.unpivot(
            index=["admin_code", "ensemble"],
            on=band5_cols,
            variable_name="forecast",
            value_name="value",
        )
        long_df = long_df.with_columns(
            pl.col("forecast").str.split("__").list.get(1).str.strptime(pl.Date, "%Y-%m-%d").alias("target_date"),
        )

        return (
            long_df.group_by(["admin_code", "target_date"])
            .agg(
                [
                    pl.col("value").mean().alias("band_5_mean"),
                    pl.col("value").median().alias("band_5_median"),
                    pl.col("value").quantile(0.75).alias("band_5_p75"),
                    pl.col("value").quantile(0.90).alias("band_5_p90"),
                    pl.col("value").max().alias("band_5_max"),
                    (pl.col("value") > 0).sum().alias("ensembles_nonzero_count"),
                ],
            )
            .sort(["admin_code", "target_date"])
        )

    def _process_zip(
        self,
        zip_bytes: io.BytesIO,
        issue_date: date,
        forecast_file_hash_map: dict,
        admin_areas: dict,
    ) -> list[FloodForecastImpact]:
        impacts = []

        with zipfile.ZipFile(zip_bytes) as z:
            for member in z.infolist():
                logger.info("Processing CSV: %s", member.filename)

                with z.open(member) as csv_file:
                    agg_df = self._parse_csv(csv_file)

                impacts.extend(
                    self._build_impacts(agg_df, issue_date, forecast_file_hash_map, admin_areas),
                )

        return impacts

    def _collect_impacts(
        self,
        sftp: paramiko.SFTPClient,
        forecast_file_hash_map: dict,
    ) -> list[FloodForecastImpact]:
        admin_areas = {aa.pcode: aa for aa in AdminArea.objects.all()}

        parent_time = self.jba_ingestion_run.run_date
        impact_path = parent_time.strftime("./mwi/impacts/%Y/%m/%d")

        try:
            files = sftp.listdir(impact_path)
        except FileNotFoundError as exc:
            raise FileNotFoundError(f"JBA impact path not found: {impact_path}") from exc

        all_impacts = []

        for filename in files:
            if not filename.endswith(".zip"):
                continue

            match = self.csv_file_pattern.match(filename)
            if not match:
                continue

            issue_date = datetime.strptime(match.group("issue_date"), "%Y%m%d").date()
            remote_zip_path = f"{impact_path}/{filename}"

            logger.info("Processing ZIP: %s", remote_zip_path)

            # No try/except — any failure here aborts the whole pipeline
            with sftp.open(remote_zip_path, "rb") as remote_file:
                zip_bytes = io.BytesIO(remote_file.read())

            self._csv_file = (filename, zip_bytes.getvalue())
            zip_bytes.seek(0)

            impacts = self._process_zip(zip_bytes, issue_date, forecast_file_hash_map, admin_areas)
            all_impacts.extend(impacts)

        if self._csv_file is None:
            raise FileNotFoundError(
                f"No impact zip in {impact_path} matched {self.csv_file_pattern.pattern!r} ({len(files)} entries listed)",
            )

        return all_impacts

    def _collect_raster_files(self, sftp: paramiko.SFTPClient) -> list[FloodForecastFile]:
        parent_time = self.jba_ingestion_run.run_date
        path = parent_time.strftime("./mwi/raster/%Y/%m/%d")

        try:
            remote_entries = sftp.listdir(path)
        except FileNotFoundError as exc:
            raise FileNotFoundError(f"JBA raster path not found: {path}") from exc

        matched = [(name, m) for name in remote_entries if (m := self.tiff_file_pattern.match(name))]
        logger.info("Found %d matching tiff file(s) of %d entries in %s", len(matched), len(remote_entries), path)

        if not matched:
            raise FileNotFoundError(
                f"No tiff in {path} matched {self.tiff_file_pattern.pattern!r} ({len(remote_entries)} entries listed)",
            )

        forecast_files = []

        for tiff_file, match in matched:
            with sftp.open(f"{path}/{tiff_file}") as f:
                content = f.read()
            forecast_files.append(self._build_forecast_file(tiff_file, match, content))

        return forecast_files

    def _build_forecast_file(self, tiff_file: str, match: re.Match[str], content: bytes) -> FloodForecastFile:
        forecast_target_date = datetime.strptime(match.group("forecast_target"), "%Y%m%d").date()
        forecast_issue_date = datetime.strptime(match.group("forecast_issue"), "%Y%m%d").date()

        logger.info(
            "Reading raster file=%s target_date=%s issue_date=%s",
            tiff_file,
            forecast_target_date,
            forecast_issue_date,
        )
        cog_file = convert_to_cog_bytes_from_bytes(content)

        return FloodForecastFile(
            forecast_issue_date=forecast_issue_date,
            forecast_target_date=forecast_target_date,
            tiff=ContentFile(cog_file, name=tiff_file),
            file_size_bytes=len(cog_file),
            ingestion_run=self.jba_ingestion_run,
            original_filename=tiff_file,
        )

    def run_from_files(self, rasters: list[tuple[str, bytes]], impacts_zip: tuple[str, bytes]) -> None:
        """Ingest raster and impact files that are already in hand: the same steps as :meth:`run`, minus SFTP.

        `rasters` are (filename, GeoTIFF bytes) pairs and `impacts_zip` is (filename, zip bytes); filenames
        must match the same patterns as the SFTP files. Used by the load_test_scenario command.
        """
        forecast_files = []
        for name, content in rasters:
            match = self.tiff_file_pattern.match(name)
            if not match:
                raise ValueError(f"Raster filename {name!r} does not match {self.tiff_file_pattern.pattern!r}")
            forecast_files.append(self._build_forecast_file(name, match, content))

        zip_name, zip_bytes = impacts_zip
        zip_match = self.csv_file_pattern.match(zip_name)
        if not zip_match:
            raise ValueError(f"Impact filename {zip_name!r} does not match {self.csv_file_pattern.pattern!r}")
        issue_date = datetime.strptime(zip_match.group("issue_date"), "%Y%m%d").date()

        self._csv_file = (zip_name, zip_bytes)
        admin_areas = {aa.pcode: aa for aa in AdminArea.objects.all()}
        forecast_file_hash_map = {f.forecast_target_date: f for f in forecast_files}
        impacts = self._process_zip(io.BytesIO(zip_bytes), issue_date, forecast_file_hash_map, admin_areas)

        self._persist(forecast_files, impacts)

    def _collect_all_data(self) -> tuple[list[FloodForecastFile], list[FloodForecastImpact]]:
        with self.connect_sftp_client(settings.JBA_SFTP_URL, settings.JBA_SFTP_PORT) as sftp:
            forecast_files = self._collect_raster_files(sftp)

            forecast_file_hash_map = {f.forecast_target_date: f for f in forecast_files}

            impacts = self._collect_impacts(sftp, forecast_file_hash_map)

        return forecast_files, impacts

    def _write_all(
        self,
        forecast_files: list[FloodForecastFile],
        impacts: list[FloodForecastImpact],
    ):
        """Persist forecast files and impacts."""
        for ff in forecast_files:
            ff.save()

        FloodForecastImpact.objects.bulk_create(impacts, batch_size=1000)

    def _save_run_metadata(self, forecast_files: list[FloodForecastFile]) -> None:
        """Record run outcome and success status on the ingestion run record."""
        run = self.jba_ingestion_run
        run.files_processed = len(forecast_files)
        issue_date = forecast_files[0].forecast_issue_date
        run.forecast_issue_time = datetime.combine(issue_date, datetime.min.time(), tzinfo=UTC)
        run.completed_at = timezone.now()
        run.status = IngestionStatus.SUCCESS

        update_fields = ["files_processed", "forecast_issue_time", "completed_at", "status", "updated_at"]
        if self._csv_file is not None:
            csv_filename, csv_bytes = self._csv_file
            run.csv.save(csv_filename, ContentFile(csv_bytes), save=False)
            update_fields.append("csv")

        run.save(update_fields=update_fields)

    def run(self):
        logger.info(
            "Starting JBA pipeline run_id=%s run_date=%s",
            self.jba_ingestion_run.id,
            self.jba_ingestion_run.run_date,
        )

        forecast_files, impacts = self._collect_all_data()
        self._persist(forecast_files, impacts)

    def _persist(self, forecast_files: list[FloodForecastFile], impacts: list[FloodForecastImpact]) -> None:
        with transaction.atomic():
            self._write_all(forecast_files, impacts)
            self._save_run_metadata(forecast_files)

        logger.info("Completed JBA pipeline run_id=%s", self.jba_ingestion_run.id)
