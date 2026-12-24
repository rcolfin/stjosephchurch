from __future__ import annotations

import logging
from functools import cached_property
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Final, cast

import google.auth.exceptions
from googleapiclient.discovery import Resource, build
from googleapiclient.errors import HttpError
from googleapiclient.http import HttpRequest, MediaFileUpload
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

from stjoseph.api import constants, models, oauth2, resources, utils

if TYPE_CHECKING:
    import datetime as dt
    from collections.abc import Callable, Iterable


logger = logging.getLogger(__name__)


class Channel:
    SCOPES: Final[list[str]] = [
        "https://www.googleapis.com/auth/youtube.force-ssl",
    ]

    def __init__(self, creds: oauth2.CredentialsManager) -> None:
        self.creds = creds

    def get_channels(self) -> dict[str, Any]:
        return self._execute_with_retry(lambda resource: resource.channels().list(part="snippet", mine=True))

    def broadcasts(
        self,
        broadcast_status: models.BroadcastStatus,
        broadcast_type: models.BroadcastType,
    ) -> Iterable[dict[str, Any]]:
        return self._get_pages(
            "items",
            part="id,snippet,status",
            broadcastStatus=broadcast_status.value,
            broadcastType=broadcast_type.value,
        )

    def list_scheduled_livestreams(self) -> Iterable[models.LiveStream]:
        return map(
            self._create_live_stream_from_item,
            self.broadcasts(models.BroadcastStatus.UPCOMING, models.BroadcastType.EVENT),
        )

    def list_completed_livestreams(self) -> Iterable[models.LiveStream]:
        return map(
            self._create_live_stream_from_item,
            self.broadcasts(models.BroadcastStatus.COMPLETED, models.BroadcastType.EVENT),
        )

    def list_stale_livestreams(self) -> Iterable[models.LiveStream]:
        """Gets all the scheduled streams for past dates that never went live."""
        return (sch for sch in self.list_scheduled_livestreams() if sch.is_stale())

    def list_misdated_livestreams(self) -> Iterable[models.LiveStream]:
        """Gets all the completed streams that went live on a different date than they were scheduled for."""
        return (sch for sch in self.list_completed_livestreams() if sch.get_aired_start() is not None)

    def get_livestream(self, broadcast_id: str) -> models.LiveStream | None:
        items = self._get_pages("items", part="id,snippet,status", id=broadcast_id)
        return next(map(self._create_live_stream_from_item, items), None)

    def list_eligible_for_deletion(self) -> Iterable[models.LiveStream]:
        """Gets all the scheduled streams that did not broadcast or were too short and can be deleted."""
        return (sch for sch in self.list_completed_livestreams() if sch.is_eligible_for_deletion())

    def get_scheduled_dates(self) -> dict[dt.datetime, str]:
        """Gets a list of the upcoming scheduled dates to id."""
        results: dict[dt.datetime, str] = {}
        for sch in self.list_scheduled_livestreams():
            if sch.scheduled_start is None:
                continue
            if sch.scheduled_start in results:
                logger.warning("Duplicate scheduled broadcast on %s.", sch.scheduled_start)

            results[sch.scheduled_start] = sch.id
        return results

    def get_duplicated_schedules_dates(self) -> dict[dt.datetime, list[str]]:
        """Gets a map of all the duplicated scheduled streams."""
        results: dict[dt.datetime, list[str]] = {}
        for sch in self.list_scheduled_livestreams():
            if sch.scheduled_start is None:
                continue
            if sch.scheduled_start in results:
                results[sch.scheduled_start].append(sch.id)
            else:
                results[sch.scheduled_start] = [sch.id]
        return {k: v for k, v in results.items() if len(v) > 1}

    def delete_broadcast(self, broadcast_id: str) -> None:
        self._execute_with_retry(lambda resource: resource.liveBroadcasts().delete(id=broadcast_id))
        logger.info("Broadcast with ID %s has been deleted.", broadcast_id)

    def schedule_broadcast(  # noqa: PLR0913
        self,
        title: str,
        description: str,
        scheduled_start_time: dt.datetime,
        scheduled_end_time: dt.datetime | None = None,
        *,
        is_public: bool = False,
        category_id: models.VideoCategory = models.VideoCategory.NONPROFITS_AND_ACTIVISM,
        dry_run: bool = False,
        recording_location: models.RecordingLocation | None = models.DEFAULT_LOCATION,
    ) -> str:
        broadcast_id = self._upsert_broadcast(
            None,
            title,
            description,
            scheduled_start_time=scheduled_start_time,
            scheduled_end_time=scheduled_end_time,
            is_public=is_public,
            dry_run=dry_run,
            category_id=category_id,
            recording_location=recording_location,
        )

        # Upload the thumbnail
        assert resources.THUMBNAIL.is_file()
        media = MediaFileUpload(resources.THUMBNAIL.as_posix(), mimetype=resources.THUMBNAIL_MIME_TYPE)
        self._execute_with_retry(lambda resource: resource.thumbnails().set(videoId=broadcast_id, media_body=media))

        logger.info(
            "Successfully scheduled ID: %s, url: %s",
            broadcast_id,
            constants.LIVE_STREAMING_URL_FMT.format(VIDEO_ID=broadcast_id),
        )

        return broadcast_id

    def update_broadcast(  # noqa: PLR0913
        self,
        broadcast_id: str,
        title: str,
        description: str,
        scheduled_start_time: dt.datetime,
        *,
        scheduled_end_time: dt.datetime | None = None,
        is_public: bool = False,
        dry_run: bool = False,
        recording_location: models.RecordingLocation | None = models.DEFAULT_LOCATION,
    ) -> str:
        broadcast_id = self._upsert_broadcast(
            broadcast_id,
            title,
            description,
            scheduled_start_time=scheduled_start_time,
            scheduled_end_time=scheduled_end_time,
            is_public=is_public,
            dry_run=dry_run,
            recording_location=recording_location,
        )
        logger.info(
            "Successfully updated scheduled ID: %s, url: %s",
            broadcast_id,
            constants.LIVE_STREAMING_URL_FMT.format(VIDEO_ID=broadcast_id),
        )
        return broadcast_id

    def update_video_details(self, video_id: str, title: str, description: str, dry_run: bool = False) -> None:
        """Updates the title and description of an existing video, preserving the rest of its snippet."""
        self._assert_description_len(description)
        logger.info("Updating video %s%s", video_id, " [DRY-RUN]" if dry_run else "")
        logger.info("Title: %s", title)
        logger.info("Description: %s", utils.truncate(description, constants.MAX_FIELD_LEN))
        if dry_run:
            return

        response = self._execute_with_retry(lambda resource: resource.videos().list(part="snippet", id=video_id))
        items = response.get("items", [])
        if not items:
            msg = f"Video {video_id} was not found"
            raise ValueError(msg)

        # Only send back the writable fields; the rest of the snippet is read-only.
        current = items[0]["snippet"]
        snippet = {k: current[k] for k in ("categoryId", "tags", "defaultLanguage") if k in current}
        snippet.update(title=title, description=description)
        request_body = {"id": video_id, "snippet": snippet}
        self._execute_with_retry(lambda resource: resource.videos().update(part="snippet", body=request_body))
        logger.info("Successfully updated video ID: %s", video_id)

    def _upsert_broadcast(  # noqa: PLR0913
        self,
        broadcast_id: str | None,
        title: str,
        description: str,
        scheduled_start_time: dt.datetime,
        *,
        scheduled_end_time: dt.datetime | None = None,
        is_public: bool = False,
        category_id: models.VideoCategory = models.VideoCategory.NONPROFITS_AND_ACTIVISM,
        dry_run: bool = False,
        recording_location: models.RecordingLocation | None = models.DEFAULT_LOCATION,
    ) -> str:
        self._assert_description_len(description)
        privacy_status = "public" if is_public else "private"
        body: dict[str, Any] = {
            "snippet": {
                "title": title,
                "description": description,
                "scheduledStartTime": utils.to_gcloud_datetime(scheduled_start_time),
                "categoryId": str(category_id),
            },
            "status": {"privacyStatus": privacy_status, "selfDeclaredMadeForKids": True},
        }

        if scheduled_end_time is not None:
            body["snippet"]["scheduledEndTime"] = utils.to_gcloud_datetime(scheduled_end_time)

        if broadcast_id is not None:
            body["id"] = broadcast_id
            logger.info("Updating mass%s", " [DRY-RUN]" if dry_run else "")
            logger.info("ID: %s", broadcast_id)

        else:
            logger.info("Scheduling mass%s", " [DRY-RUN]" if dry_run else "")

        logger.info("Start Time: %s", scheduled_start_time)
        if scheduled_end_time is not None:
            logger.info("Stop Time: %s", scheduled_end_time)

        logger.info("Title: %s", title)
        logger.info("Visibility: %s", privacy_status)
        logger.info("Description: %s", utils.truncate(description, constants.MAX_FIELD_LEN))

        if dry_run:
            return constants.NO_OP

        if broadcast_id is None:
            broadcast_response = self._execute_with_retry(
                lambda resource: resource.liveBroadcasts().insert(
                    part="snippet,status",
                    body=body,
                )
            )
        else:
            broadcast_response = self._execute_with_retry(
                lambda resource: resource.liveBroadcasts().update(
                    part="snippet,status",
                    body=body,
                )
            )

        video_id = cast("str", broadcast_response["id"])

        # Update the video category
        request_body: dict[str, Any] = {"id": video_id, "snippet": body["snippet"]}
        update_parts = "snippet"
        if recording_location is not None:
            request_body["recordingDetails"] = recording_location.to_recording_details()
            update_parts = "snippet,recordingDetails"

        self._execute_with_retry(lambda resource: resource.videos().update(part=update_parts, body=request_body))

        return video_id

    @cached_property
    @retry(
        retry=retry_if_exception(lambda exception: isinstance(exception, AttributeError)),
        wait=wait_exponential(),
        stop=stop_after_attempt(constants.MAX_RETRIES),
    )
    def _resource(self) -> Resource:
        logger.debug("Creating Resource")
        credentials = self.creds.create_oauth_credentials(self.SCOPES)
        return build("youtube", "v3", credentials=credentials, cache_discovery=False)

    def _reset_resource(self) -> None:
        logger.debug("Resetting resource.")
        self.__dict__.pop("_resource", None)
        self.creds.invalidate_token()

    def _get_pages(self, select_key: str, **kwargs: Any) -> Iterable[Any]:  # noqa: ANN401
        next_page_token: str | None = None
        start_idx = 0
        page_count = 1
        while True:

            def get_request(resource: Resource, next_page_token: str | None = next_page_token) -> HttpRequest:
                return cast(
                    "HttpRequest",
                    resource.liveBroadcasts().list(
                        pageToken=next_page_token,
                        **kwargs,
                    ),
                )

            results = self._execute_with_retry(get_request)
            values = cast("list[dict[str, Any]]", results.get(select_key, []))

            total_len = start_idx + len(values)
            logger.debug("Page: %d (%d-%d %s)", page_count, start_idx, total_len, select_key)

            yield from values

            next_page_token = results.get("nextPageToken")
            if next_page_token is None:
                break

            start_idx = total_len
            page_count += 1

    @retry(
        retry=retry_if_exception(
            lambda exception: (
                isinstance(exception, google.auth.exceptions.RefreshError)
                or (isinstance(exception, HttpError) and not Channel._is_live_streaming_not_enabled_error(exception))
            )
        ),
        wait=wait_exponential(),
        stop=stop_after_attempt(constants.MAX_RETRIES),
    )
    def _execute_with_retry(self, request_factory: Callable[[Resource], HttpRequest]) -> dict[str, Any]:
        try:
            return request_factory(self._resource).execute()
        except HttpError as e:
            if self._is_invalid_token_error(e):
                logger.exception("Token failed to be refreshed", exc_info=False)
                self._reset_resource()
            raise
        except google.auth.exceptions.RefreshError:
            logger.exception("Token failed to be refreshed", exc_info=False)
            self._reset_resource()
            raise

    @staticmethod
    def _is_invalid_token_error(e: HttpError) -> bool:
        """
        Determines if the error is due to the token itself, as opposed to e.g. an exhausted quota (also a 403).
        """
        if e.status_code == HTTPStatus.UNAUTHORIZED:
            return True
        details = e.error_details if isinstance(e.error_details, list) else []
        return e.status_code == HTTPStatus.FORBIDDEN and any(
            isinstance(d, dict) and d.get("reason") == "insufficientPermissions" for d in details
        )

    @staticmethod
    def _is_live_streaming_not_enabled_error(e: HttpError) -> bool:
        """
        Determines if the error is due to live streaming not being enabled on the channel, a permanent
        account-level restriction that retrying cannot resolve.
        """
        details = e.error_details if isinstance(e.error_details, list) else []
        return e.status_code == HTTPStatus.FORBIDDEN and any(
            isinstance(d, dict) and d.get("reason") == "liveStreamingNotEnabled" for d in details
        )

    @staticmethod
    def _parse_datetime(date_string: str | None) -> dt.datetime | None:
        return utils.parse_gcloud_datetime(date_string) if date_string is not None else None

    @staticmethod
    def _create_live_stream_from_item(item: dict[str, Any]) -> models.LiveStream:
        snippet = item["snippet"]
        scheduled_start = Channel._parse_datetime(snippet.get("scheduledStartTime"))
        published = Channel._parse_datetime(snippet.get("publishedAt"))
        actual_start = Channel._parse_datetime(snippet.get("actualStartTime"))
        actual_end = Channel._parse_datetime(snippet.get("actualEndTime"))
        return models.LiveStream(
            item["id"], snippet["title"], snippet["description"], published, scheduled_start, actual_start, actual_end
        )

    @staticmethod
    def _assert_description_len(description: str) -> None:
        if len(description) > constants.MAX_DESCRIPTION_LENGTH:
            msg = f"Description is larger than {constants.MAX_DESCRIPTION_LENGTH}"
            raise ValueError(msg)
