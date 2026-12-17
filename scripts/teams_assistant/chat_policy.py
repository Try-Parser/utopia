"""Known Graph chat kinds share one owner-controlled reply policy.

Two owner preferences adjust it per chat: a group chat listed in reply_behavior.watched_group_chats needs no
@-mention (the classifier still decides whether chatter needs an answer), and a chat whose topic starts with
one of reply_behavior.ignored_chat_topic_prefixes is never answered, mention or not.
"""


def _preferences(behavior):
    return behavior if isinstance(behavior, dict) else {}


def chat_policy(kind, chat=None, behavior=None):
    preferences = _preferences(behavior)
    topic = chat.get('topic') if isinstance(chat, dict) else None
    if isinstance(topic, str) and topic.strip().startswith(tuple(preferences.get('ignored_chat_topic_prefixes') or ())):
        return None
    if kind == 'oneOnOne':
        return {'setting':'direct_messages','requires_mention':False}
    if kind in ('group','meeting'):
        watched = isinstance(chat, dict) and chat.get('id') in (preferences.get('watched_group_chats') or ())
        return {'setting':'group_mentions','requires_mention':not watched}
    return None


def addressing_scope(destination, require_mention, behavior):
    """The reply switch an addressed message needs; a watched group chat keeps the group switch."""
    if destination.get('kind') == 'channel':
        return 'channel_mentions'
    if require_mention or destination.get('chat_id') in (_preferences(behavior).get('watched_group_chats') or ()):
        return 'group_mentions'
    return 'direct_messages'
