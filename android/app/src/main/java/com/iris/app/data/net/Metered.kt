package com.iris.app.data.net

import android.content.Context
import android.net.ConnectivityManager

/** Whether data on the current network may cost money; assumed so when it cannot be told. */
fun isActiveNetworkMetered(context: Context): Boolean =
    context.getSystemService(ConnectivityManager::class.java)?.isActiveNetworkMetered ?: true
