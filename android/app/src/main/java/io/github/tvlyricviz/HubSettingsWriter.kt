package io.github.tvlyricviz

import org.json.JSONArray
import org.json.JSONObject

sealed class WriteResult {
    data object Saved : WriteResult()
    data object Unreachable : WriteResult()
    data object NotSent : WriteResult()
    data class SentToHub(val id: Int) : WriteResult()
}

/**
 * Settings changed in the side menu go to the hub as a `set` message. The hub writes them to
 * Home Assistant when its bridge is on, so HA stays the authority, and the new values come back
 * to every TV from there.
 */
class HubSettingsWriter(private val session: VisualizerSession) {
    fun clear() = Unit

    suspend fun write(key: String, value: Any?, @Suppress("UNUSED_PARAMETER") displayName: String? = null): WriteResult {
        val values = JSONObject()
        when (value) {
            is List<*> -> values.put(key, JSONArray(value))
            else -> values.put(key, value ?: JSONObject.NULL)
        }
        val id = session.sendSet(values)
        android.util.Log.i(VisualizerSession.TAG, "hub set $values -> ${if (id < 0) "not sent" else "id $id"}")
        return if (id < 0) WriteResult.NotSent else WriteResult.SentToHub(id)
    }
}
