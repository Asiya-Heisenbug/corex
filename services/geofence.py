def point_in_polygon(lat, lng, polygon):
    inside = False
    if not polygon:
        return False
    j = len(polygon) - 1
    for i in range(len(polygon)):
        yi, xi = polygon[i]
        yj, xj = polygon[j]
        if ((xi > lng) != (xj > lng)) and (lat < (yj - yi) * (lng - xj) / ((xj - xi) or 1e-12) + yi):
            inside = not inside
        j = i
    return inside
