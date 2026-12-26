#!/usr/bin/env python3

import argparse
import json
import logging
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Self
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from bs4 import BeautifulSoup, Tag
from pydantic import BaseModel
from pydantic_core import to_jsonable_python

DEFAULT_TIMETABLE_URL = "https://www.swanagerailway.co.uk/calendar"

logger = logging.getLogger(__name__)


class Stop(BaseModel):
    station: str
    time: str | None


class Train(BaseModel):
    service: str | None
    stops: list[Stop]


class Route(BaseModel):
    direction: str
    trains: list[Train]

    @classmethod
    def parse_route(cls, table: Tag) -> Self:
        rows = table.find_all("tr")
        if not rows:
            raise ValueError("Timetable table has no rows")

        header_cells = rows[0].find_all(["th", "td"])
        if len(header_cells) < 2:
            raise ValueError("Timetable table has an invalid header")

        direction = clean_text(header_cells[0].get_text(" ", strip=True))
        services = [
            clean_text(cell.get_text(" ", strip=True)) for cell in header_cells[1:]
        ]

        station_rows: list[tuple[str, list[str | None]]] = []
        for row in rows[1:]:
            cells = row.find_all(["th", "td"])
            if not cells:
                continue

            if len(cells) != len(header_cells):
                raise ValueError(
                    f"Row has {len(cells)} cells; expected {len(header_cells)}"
                )

            station = clean_text(cells[0].get_text(" ", strip=True))
            times = [
                normalize_time(clean_text(cell.get_text(" ", strip=True)))
                for cell in cells[1:]
            ]
            station_rows.append((station, times))

        # Ignore completely blank columns, such as the final placeholder in
        # some of the Christmas timetable tables.
        valid_columns = [
            index
            for index, service in enumerate(services)
            if service or any(times[index] for _, times in station_rows)
        ]

        trains: list[Train] = []
        for index in valid_columns:
            trains.append(
                Train(
                    service=services[index] or None,
                    stops=[
                        Stop(
                            station=station,
                            time=times[index],
                        )
                        for station, times in station_rows
                    ],
                )
            )

        return cls(
            direction=direction,
            trains=trains,
        )


class Timetable(BaseModel):
    timetable_id: int
    title: str
    routes: list[Route]

    @classmethod
    def parse_timetable(cls, soup: BeautifulSoup, modal_id: str) -> Self:
        modal = soup.find("div", id=modal_id)
        if modal is None:
            raise ValueError(f"Could not find modal #{modal_id}")

        title_element = modal.select_one(".modal-title")
        if title_element is None:
            raise ValueError(f"Modal #{modal_id} has no title")

        title = title_element.get_text(" ", strip=True)
        date_element = title_element.find("span")

        if date_element is not None:
            title = title.replace(
                date_element.get_text(" ", strip=True),
                "",
            ).strip()

        title = title.rstrip("-").strip()

        routes: list[Route] = []
        for table in modal.select(".times-table table"):
            routes.append(Route.parse_route(table))

        if len(routes) == 0:
            raise ValueError(f"Modal #{modal_id} contains no timetable tables")

        return cls(
            timetable_id=int(modal_id.rsplit("-", 1)[1]),
            title=title,
            routes=routes,
        )


class CallingPoint(BaseModel):
    locationName: str
    st: str


class TrainService(BaseModel):
    std: str
    serviceType: str
    specialService: bool
    operator: str
    direction: str
    origin: str
    destination: str
    subsequentCallingPoints: list[CallingPoint] = []
    serviceID: str


class StationPayload(BaseModel):
    generatedAt: str
    date: str
    stationID: str
    stationName: str
    timetableID: int
    timetableTitle: str
    trainServices: list[TrainService] = []


class Station(BaseModel):
    stationID: str
    stationName: str


def clean_text(text: str) -> str:
    return " ".join(text.split())


def generate_station_id(name: str) -> str:
    station_id = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    if not station_id:
        raise ValueError(f"Cannot create a station ID from {name!r}")
    return station_id


def normalize_time(text: str) -> str | None:
    if not text:
        return None
    if not re.fullmatch(r"\d{4}", text):
        raise ValueError(f"Unexpected timetable time: {text!r}")
    return f"{text[:2]}:{text[2:]}"


def parse_html(html: str) -> dict[str, Timetable]:
    logger.info("Parsing HTML...")

    soup = BeautifulSoup(html, "html.parser")
    date_to_modal: dict[str, str] = {}

    for day in soup.select("td.day[data-date]"):
        date = day.get("data-date")
        button = day.select_one("button[data-target]")
        if (not isinstance(date, str)) or button is None:
            continue

        target = button.get("data-target")
        if not (isinstance(target, str) and target.startswith("#times-modal-")):
            continue

        modal_id = target[1:]

        if date in date_to_modal and date_to_modal[date] != modal_id:
            raise ValueError(f"Date {date} maps to multiple timetables")

        date_to_modal[date] = modal_id

    if len(date_to_modal) == 0:
        raise ValueError("No date-to-timetable links found")

    timetables: dict[str, Timetable] = {}

    for date in sorted(date_to_modal):
        modal_id = date_to_modal[date]
        timetables[date] = Timetable.parse_timetable(soup, modal_id)

    return timetables


def build_station_payloads(
    payload: dict[str, Timetable], generated_at: str
) -> dict[str, dict[str, StationPayload]]:
    station_payloads: dict[str, dict[str, StationPayload]] = {}

    for date, timetable in payload.items():
        date_stations: dict[str, StationPayload] = {}

        for route_index, route in enumerate(timetable.routes):
            for train_index, train in enumerate(route.trains):
                timed_stops = [stop for stop in train.stops if stop.time is not None]
                if not timed_stops:
                    continue

                origin = timed_stops[0].station
                destination = timed_stops[-1].station

                # Some special services like "Yuletide Express" have no additional stops,
                # but we still want to display their departure
                special_service = len(timed_stops) == 1

                for station_index, stop in enumerate(train.stops):
                    if stop.time is None:
                        continue

                    station_name = stop.station
                    station_id = generate_station_id(station_name)
                    if station_id not in date_stations:
                        date_stations[station_id] = StationPayload(
                            generatedAt=generated_at,
                            date=date,
                            stationID=station_id,
                            stationName=station_name,
                            timetableID=timetable.timetable_id,
                            timetableTitle=timetable.title,
                        )
                    elif date_stations[station_id].stationName != station_name:
                        raise ValueError(
                            f"Station ID {station_id!r} maps to multiple names"
                        )

                    calling_points = [
                        CallingPoint(
                            locationName=later_stop.station,
                            st=later_stop.time,
                        )
                        for later_stop in train.stops[station_index + 1 :]
                        if later_stop.time is not None
                    ]
                    service_id = f"{date}-{station_id}-{stop.time.replace(':', '')}-{route_index}-{train_index}"

                    # Only include departures, not final arrival station of standard services
                    if len(calling_points) > 0 or special_service:
                        date_stations[station_id].trainServices.append(
                            TrainService(
                                serviceID=service_id,
                                std=stop.time,
                                serviceType=train.service or "Train",
                                specialService=special_service,
                                operator="Swanage Railway",
                                direction=route.direction,
                                origin=origin,
                                destination=destination,
                                subsequentCallingPoints=calling_points,
                            )
                        )

        for station in date_stations.values():
            station.trainServices.sort(
                key=lambda service: (service.std, service.serviceID)
            )

        station_payloads[date] = date_stations

    return station_payloads


def write_json(path: Path, payload: Any) -> None:
    logger.info(f"Writing '{str(path)}'...")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as output:
        json.dump(to_jsonable_python(payload), output, ensure_ascii=False, indent=2)
        output.write("\n")


def write_station_files(payload: dict[str, Timetable], output_dir: Path) -> None:
    logger.info("Generating JSON files...")

    generated_at = datetime.now(timezone.utc).isoformat()
    station_payloads = build_station_payloads(payload, generated_at)
    all_stations: dict[str, str] = {}

    output_dir.mkdir(parents=True, exist_ok=True)

    date_index: list[dict[str, str]] = []
    for date in sorted(station_payloads):
        date_parts = date.split("-")
        date_path = Path(*date_parts)
        date_dir = output_dir / date_path
        date_dir.mkdir(parents=True, exist_ok=True)

        stations = station_payloads[date]
        station_index: list[dict[str, str]] = []
        for station_id in sorted(stations):
            station = stations[station_id]
            station_index.append(
                {
                    "id": station_id,
                    "name": station.stationName,
                    "file": f"{station_id}.json",
                }
            )
            write_json(date_dir / f"{station_id}.json", station)

            if station_id not in all_stations:
                all_stations[station_id] = station.stationName

        write_json(
            date_dir / "index.json",
            {
                "generatedAt": generated_at,
                "date": date,
                "stations": station_index,
            },
        )
        date_index.append(
            {
                "date": date,
                "file": f"{date_path}/index.json",
            }
        )

    write_json(
        output_dir / "index.json",
        {
            "generatedAt": generated_at,
            "dates": date_index,
        },
    )

    write_json(
        output_dir / "stations.json",
        {
            "generatedAt": generated_at,
            "stations": [
                Station(stationID=k, stationName=v) for k, v in all_stations.items()
            ],
        },
    )


def read_source(source: str) -> str:
    logger.info(f"Reading source '{source}'...")

    parsed = urlparse(source)
    if parsed.scheme in ("http", "https"):
        request = Request(
            source,
            headers={"User-Agent": "Mozilla/5.0"},
        )

        with urlopen(request, timeout=30) as response:
            charset = response.headers.get_content_charset() or "utf-8"
            return response.read().decode(charset)

    return Path(source).read_text(encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Convert Swanage Railway timetable HTML to JSON API files"
    )
    parser.add_argument(
        "source",
        nargs="?",
        default=DEFAULT_TIMETABLE_URL,
        help="HTML file or URL",
    )
    parser.add_argument(
        "-o",
        "--output",
        default="web/api",
        help="Output directory, or - for full timetable on stdout",
    )
    args = parser.parse_args()

    if args.output == "-":
        logging.basicConfig(level=logging.WARNING)
    else:
        logging.basicConfig(level=logging.INFO)

    source = read_source(args.source)
    timetables = parse_html(source)

    if args.output == "-":
        json.dump({"timetables": to_jsonable_python(timetables)}, sys.stdout, indent=2)
        sys.stdout.write("\n")
    else:
        write_station_files(timetables, Path(args.output))

    logger.info("Finished.")


if __name__ == "__main__":
    main()
