"""One saved edit of a Moment through the app's editor owner, on the desktop of the job."""
import json
import time
import traceback

from native.agent.errors import AgentError, Cancelled
from native.agent.studio import US
from native.services.workspace_editor import CRASHED, RECOVERED, STOPPED

TICKS = 254_016_000_000  # Native clock ticks per second.
FORMATS = ('landscape', 'portrait')
CLOSE_SECONDS = 120


class EditSession:
    """``with EditSession(...) as edit``: saves on success, and keeps the last saved edit on an error."""
    def __init__(self, studio, moment_id, context):
        self.studio, self.moment_id, self.context = studio, moment_id, context
        self.moment, self.kit, self.layout = studio.layout_of(moment_id)

    def __enter__(self):
        from native.core.project_store import ProjectStore
        self.store = ProjectStore(self.studio.moment_directory(self.moment_id))
        self.controller = self.studio.controller()
        self.context.progress('Opening the editor in the background.')
        outcome = self.controller.open(self.moment_id, self.moment.revision, profile_id=self.layout[0],
                                       scene_key=self.layout[1], cancel=self.context.cancel)
        self.saving, self.opened = False, outcome.state == 'open'
        if not self.opened:
            self._discard()
            if self.context.cancel.is_set():
                raise Cancelled
            if 'open in another Clipline window' in outcome.message:
                raise AgentError('MOMENT_OPEN', outcome.message, 'Save and close this Moment in the app, then resume the job.')
            if 'It is kept in' in outcome.message or 'cannot tell which edit' in outcome.message:
                raise AgentError('UNSAVED_EDIT', outcome.message, 'A person must decide about that edit in the app.')
            raise AgentError('EDITOR_FAILED', 'The editor did not open this Moment.', 'Run `job resume` to try again.',
                             detail=outcome.message)
        recovered = outcome.message == RECOVERED
        # The software renderer needs longer than the app's own limit for one command.
        self.controller._session.bridge.timeout = 60
        self.captions = self.words = None
        if recovered:
            self._save()
            raise AgentError('EDIT_RECOVERED', 'The editor had stopped before its last save reached the library. That save is now the '
                             'saved edit, and nothing else changed.',
                             'Run `edit-moment` without changes to read it, then give only the changes that are still missing.')
        return self

    def __exit__(self, kind, error, trace):
        if kind is None:
            self._save()
        else:
            self._discard()

    def _save(self):
        self.context.progress('Saving the edit.')
        self.saving = True
        outcome = self.controller.save_and_close()
        deadline = time.monotonic() + CLOSE_SECONDS
        while outcome.state == 'close_pending' and time.monotonic() < deadline:
            time.sleep(0.5)
            outcome = self.controller.check_close()
        if outcome.state != 'closed' or outcome.message in (CRASHED, STOPPED):
            self._discard()
            raise AgentError('SAVE_FAILED', 'The editor did not confirm the saved edit.',
                             'Run `show-moment` to see what is saved, then `job resume`.', detail=outcome.message)

    def _discard(self):
        """End the editor without saving. The last saved edit stays the current one."""
        controller = self.controller
        for _ in range(2):
            if controller.status().app_close_allowed:
                break
            if controller._captions is not None and controller._captions.unsettled:
                controller.observe_captions(cleanup=True)
            controller.cleanup()
        # A save that began can be newer than the library. The next edit opens it and looks.
        if self.opened and not self.saving:
            self._release()

    def _release(self):
        from native.services.managed_exit import release_abandoned
        try:
            release_abandoned(self.store, self.controller._validate_final_identity)
        except Exception:
            traceback.print_exc()  # The next command that needs this Moment reports it.

    # --- native commands ----------------------------------------------------------------------
    def command(self, name, params=None):
        from native.services.filmcraft_bridge import NativeCommandError
        self.context.check()
        try:
            return self.controller._session.bridge.execute(name, params or {})
        except NativeCommandError as error:
            raise AgentError('EDIT_REFUSED', 'The editor refused this change, so nothing was saved.',
                             'Run `show-moment`, then give times that are inside the clip.', detail=error.reason) from error

    def owner(self):
        return self.command('clipline.validate')['owners'][0]

    def sequence(self, owner, role):
        return self.command('sequence.inspect', {'item': owner['sequences'][role]})

    def segments(self):
        """Kept parts of the recording in timeline order, with the gameplay clip that names each one."""
        owner = self.owner()
        clips = {role['clips']['portrait']: unit['id'] for unit in owner['units'] for role in unit['roles']
                 if role['role'] == 'gameplay'}
        portrait = self.sequence(owner, 'portrait')
        rate = portrait['settings']['frame_rate']
        rows = [{'clip': item['clip'], 'start': item['startFrame'], 'end': item['endFrame'],
                 'source_start': item['sourceIn'] / TICKS, 'source_end': item['sourceOut'] / TICKS}
                for track in portrait['video'] for item in track['items'] if item['clip'] in clips]
        return sorted(rows, key=lambda row: row['start']), rate['num'] / rate['den'], rate

    def cut(self, ranges):
        """Remove timeline ranges, given in seconds of the clip as it is now, from every format at once."""
        rows, fps, rate = self.segments()
        length = rows[-1]['end']
        wanted = []
        for start, end in sorted(ranges):
            first, last = max(0, round(start * fps)), min(length, round(end * fps))
            if first >= last:
                raise AgentError('BAD_CUT', f'The cut from {start:g} to {end:g} s is empty or outside this clip of {length / fps:g} s.',
                                 'Give cuts in seconds of the clip as it is now.')
            if wanted and first <= wanted[-1][1]:
                wanted[-1][1] = max(last, wanted[-1][1])
            else:
                wanted.append([first, last])
        if sum(last - first for first, last in wanted) > length - fps:
            raise AgentError('BAD_CUT', 'These cuts leave less than one second of the clip.', 'Give shorter cuts.')
        # The editor accepts clips of the open sequence only, and carries the cut over to the other one.
        self.command('sequence.open', {'item': self.owner()['sequences']['portrait']})
        for first, last in reversed(wanted):
            for frame in (first, last):
                inside = next((row for row in self.segments()[0] if row['start'] < frame < row['end']), None)
                if inside is not None:
                    self.command('timeline.razor', {'clip': inside['clip'], 'time': frame * TICKS * rate['den'] // rate['num']})
            removed = [row['clip'] for row in self.segments()[0] if row['start'] >= first and row['end'] <= last]
            self.command('edit.rippleDelete', {'clips': removed})

    # --- titles -------------------------------------------------------------------------------
    def titles(self):
        from native.services.workspace_creative import KEY
        owner = self.owner()
        records = json.loads(self.command('metadata.get', {'item': owner['owner']})['metadata'].get(KEY, '[]'))
        rows = []
        for role in FORMATS:
            sequence = self.sequence(owner, role)
            live = {item['clip']: item for track in sequence['video'] for item in track['items']}
            rate = sequence['settings']['frame_rate']
            for record in records:
                if record.get('sequence') == sequence['id'] and record.get('clip') in live:
                    item = live[record['clip']]
                    rows.append({**record, 'format': role, 'start': round(item['startFrame'] * rate['den'] / rate['num'], 3),
                                 'end': round(item['endFrame'] * rate['den'] / rate['num'], 3)})
        return rows

    def clear_titles(self, kinds=('hook', 'cta')):
        for title in self.titles():
            if title['kind'] in kinds:
                self.command('sequence.open', {'item': title['sequence']})
                self.command('edit.clear', {'clips': [title['clip']]})

    def add_title(self, format_name, draft):
        from native.services.workspace_creative import WorkspaceCreative
        creative = WorkspaceCreative(self.controller)
        ready = creative.context()
        if ready.state != 'ready':
            raise AgentError('TITLE_REFUSED', 'The title could not be added.', detail=ready.message)
        outcome = creative.apply(ready.token, format_name, draft)
        if outcome.state != 'applied':
            raise AgentError('TITLE_REFUSED', f'The title could not be added to the {format_name} version.',
                             'Use a shorter text, then try again.', detail=outcome.message)
        return outcome.applied

    # --- captions -----------------------------------------------------------------------------
    def caption_context(self, profile_sha256=None):
        """Read once per session and model: the app hashes the whole model each time."""
        known = self.captions
        if known is not None and profile_sha256 in (None, known.profile_sha256):
            return known
        outcome = self.controller.caption_context(self.moment_id, self.moment.revision, cancel=self.context.cancel,
                                                  **({'profile_sha256': profile_sha256} if profile_sha256 else {}))
        self.context.check()
        if not outcome.context_token:
            raise AgentError('CAPTIONS_REFUSED', 'The captions of this Moment cannot be read.', detail=outcome.message)
        self.captions, self.words = outcome, outcome.repair
        return outcome

    def ensure_captions(self, profile_sha256, *, again=False):
        """Put the saved words back in the edit, or make new ones when there are none."""
        saved = self.caption_context()
        if self.words is None or again:
            self.generate_captions(profile_sha256)
        elif self.words.state != 'saved_applied':
            self._applied(saved.context_token, saved)

    def generate_captions(self, profile_sha256):
        context = self.caption_context(profile_sha256)
        if not context.can_generate or not context.streams:
            raise AgentError('CAPTIONS_REFUSED', context.message or 'This Moment has no sound to caption.')
        stream = context.streams[0]
        tracks = [{'sequence': group['sequence'], 'track': group['tracks'][0]['id']} for group in context.track_choices]
        outcome = self.controller.generate_captions(
            context.context_token, {'stream_index': stream['stream_index'], 'channels': stream['channels'], 'tracks': tracks},
            cancel=self.context.cancel)
        self.context.check()
        if outcome.state != 'proposal':
            raise AgentError('CAPTIONS_FAILED', 'The captions could not be made.', 'Run `job resume` to try again.',
                             detail=outcome.message)
        proposal = outcome.proposal
        if not proposal['word_count']:
            raise AgentError('NO_SPEECH', 'No speech was found in this Moment, so it has no captions.',
                             'Export it without captions, or choose another audio track with create-moment.')
        accepted = self.controller.accept_caption_proposal(
            context.context_token, proposal['job_id'], proposal['transcript_id'], proposal['hypothesis_id'],
            proposal['alignment_id'])
        self._applied(context.context_token, accepted)

    def _applied(self, token, outcome):
        if outcome.repair is not None and outcome.repair.state == 'saved_pending' and outcome.repair.can_apply:
            outcome = self.controller.repair_captions(token, 'apply', outcome.repair)
        if outcome.repair is None or outcome.repair.state != 'saved_applied':
            raise AgentError('CAPTIONS_NEED_REVIEW', 'The words are saved, but some have no timing, so they are not in the clip yet.',
                             'Open this Moment in the app and use Captions to set the timing.', detail=outcome.message)
        self.words = outcome.repair
        return self.words

    def correct_words(self, corrections):
        """Spelling corrections by word id, or by the wrong word wherever it occurs."""
        context = self.caption_context()
        view = self.words
        if view is None:
            raise AgentError('NO_CAPTIONS', 'This Moment has no captions to correct.', 'Run `captions` first.')
        for correction in corrections:
            if 'word' in correction:
                ids = [word.id for word in view.words if word.id == correction['word']]
            else:
                wrong = plain(correction['from'])
                ids = [word.id for word in view.words if plain(word.text) == wrong]
            if not ids and 'from' in correction and any(plain(word.text) == plain(correction['to']) for word in view.words):
                continue  # Already corrected.
            if not ids:
                raise AgentError('WORD_NOT_FOUND', f'No caption word matches "{correction.get("word") or correction["from"]}".',
                                 'Run `show-moment` to see each word and its id. A correction replaces one word.')
            for word_id in ids:
                self.context.check()
                old = next(word.text for word in view.words if word.id == word_id)
                text = correction['to'] if 'word' in correction else keep_marks(old, correction['to'])
                if text != old:
                    view = self._applied(context.context_token,
                                         self.controller.repair_captions(context.context_token, 'replace', view,
                                                                         word_id=word_id, text=text))
        return view


def plain(text):
    return text.strip(' .,!?;:"\'…').casefold()


def keep_marks(old, new):
    """``new`` with the punctuation that surrounded the replaced word."""
    core = old.strip(' .,!?;:"\'…')
    if not core:
        return new
    before, _, after = old.partition(core)
    return before + new + after


def timeline_view(segments, fps, words):
    """Words on the clip's own clock. A word that was cut away is left out."""
    rows = []
    for word in words:
        if word.start_us is None or word.end_us is None:
            continue
        for segment in segments:
            if segment['source_start'] <= word.start_us / US < segment['source_end']:
                shift = segment['start'] / fps - segment['source_start']
                rows.append({'id': word.id, 'text': word.text, 'start': round(word.start_us / US + shift, 3),
                             'end': round(min(word.end_us / US, segment['source_end']) + shift, 3)})
                break
    return rows
