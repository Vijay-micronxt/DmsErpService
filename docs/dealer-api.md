# Pacific dealer API: items and enquiries

Base URL: `https://pacific-inc.storenxt.in/api/method/dms_erp.sales.dealer_portal_api.`
Header on every call: `Authorization: token <API_KEY>:<API_SECRET>`

Use the item's `id` from get_catalog as `item`. Sample values below are from a test system; long lists are cut to one entry.

## Setting up a dealer (Pacific staff)

1. In ERP Desk create a User, tick only the role **DMS Dealer**, leave "Send Welcome Email" off, set no password, and save.
2. On the **User Details** tab set **Dealer** to the dealer's Customer, and save.
3. **Settings > API Access > Generate Keys**. The secret is shown once.
4. Switch on the dealer's items (Catalog assignment). With none switched on, `get_catalog` is empty.

To stop a key, generate new ones or disable the User. There is no call-rate limit.

## 1. get_catalog - list and search items

Request
```
GET https://pacific-inc.storenxt.in/api/method/dms_erp.sales.dealer_portal_api.get_catalog?limit=1&search=300X300%20MYT
Authorization: token <API_KEY>:<API_SECRET>
```

Response (200)
```json
{
  "message": {
    "items": [
      {
        "id": "300X300 MYT Moroccan MR-165 (11Pcs Pkg)",
        "code": "300X300 MYT Moroccan MR-165 (11Pcs Pkg)",
        "name": "300X300 MYT Moroccan MR-165 (11Pcs Pkg)",
        "dealerCode": "YOUR-CODE",
        "size": "300x300mm",
        "thickness": null,
        "finish": null,
        "color": null,
        "baseColour": null,
        "colourAttribute1": null,
        "colourAttribute2": null,
        "designAttribute1": null,
        "designAttribute2": null,
        "series": null,
        "category": "All Item Groups",
        "hsnCode": "69072300",
        "images": [],
        "piecesPerBox": 11.0,
        "stockUom": "Box",
        "sqftPerBox": 0.0,
        "weightPerBoxKg": 15.0,
        "heightMm": 300.0,
        "widthMm": 300.0,
        "status": "Active",
        "statusLabel": "Active",
        "inTransitQty": 23.0,
        "inTransitEta": "2026-06-06",
        "inStock": false
      }
    ],
    "total": 1,
    "limit": 1,
    "offset": 0
  }
}
```

## 2. get_item - one item

Request
```
GET https://pacific-inc.storenxt.in/api/method/dms_erp.sales.dealer_portal_api.get_item?item=300X300%20MYT%20Moroccan%20MR-165%20%2811Pcs%20Pkg%29
Authorization: token <API_KEY>:<API_SECRET>
```

Response (200)
```json
{
  "message": {
    "id": "300X300 MYT Moroccan MR-165 (11Pcs Pkg)",
    "code": "300X300 MYT Moroccan MR-165 (11Pcs Pkg)",
    "name": "300X300 MYT Moroccan MR-165 (11Pcs Pkg)",
    "dealerCode": "YOUR-CODE",
    "size": "300x300mm",
    "thickness": null,
    "finish": null,
    "color": null,
    "baseColour": null,
    "colourAttribute1": null,
    "colourAttribute2": null,
    "designAttribute1": null,
    "designAttribute2": null,
    "series": null,
    "category": "All Item Groups",
    "hsnCode": "69072300",
    "images": [],
    "piecesPerBox": 11.0,
    "stockUom": "Box",
    "sqftPerBox": 0.0,
    "weightPerBoxKg": 15.0,
    "heightMm": 300.0,
    "widthMm": 300.0,
    "status": "Active",
    "statusLabel": "Active",
    "inTransitQty": 23.0,
    "inTransitEta": "2026-06-06",
    "inStock": false
  }
}
```

## 3. check_availability - stock for a quantity (enteredBoxes = boxes)

Request
```
GET https://pacific-inc.storenxt.in/api/method/dms_erp.sales.dealer_portal_api.check_availability?items=%5B%7B%22item%22%3A%20%22300X300%20MYT%20Moroccan%20MR-165%20%2811Pcs%20Pkg%29%22%2C%20%22enteredBoxes%22%3A%2010%7D%5D
Authorization: token <API_KEY>:<API_SECRET>
```

Response (200)
```json
{
  "message": [
    {
      "item": "300X300 MYT Moroccan MR-165 (11Pcs Pkg)",
      "boxes": 10.0,
      "available": false,
      "availableBoxes": 0.0,
      "shortfallBoxes": 10.0,
      "batches": [],
      "inTransit": {
        "boxes": 23.0,
        "eta": "2026-06-06",
        "days": 0,
        "totalBoxes": 23.0
      }
    }
  ]
}
```

## 4. raise_inquiry - enquiry for one item (qty = boxes)

Request
```
POST https://pacific-inc.storenxt.in/api/method/dms_erp.sales.dealer_portal_api.raise_inquiry
Authorization: token <API_KEY>:<API_SECRET>
Content-Type: application/json

{
  "item": "300X300 MYT Moroccan MR-165 (11Pcs Pkg)",
  "qty": 10
}
```

Response (200)
```json
{
  "message": {
    "id": "INQ-2026-00032",
    "number": "INQ-2026-00032",
    "date": "2026-12-21",
    "createdAt": "2026-12-21 15:20:23.174073",
    "status": "Open",
    "itemCount": 1,
    "expectedDelivery": null,
    "customerPo": null,
    "items": [
      {
        "lineId": "7tn4rc4427",
        "productId": "300X300 MYT Moroccan MR-165 (11Pcs Pkg)",
        "requestedStyle": null,
        "qty": 10.0,
        "enteredQty": null,
        "enteredUom": null,
        "enteredBoxes": null,
        "damagedStock": false,
        "preferredBatchNo": null,
        "available": false,
        "availabilityStatus": "Out of Stock",
        "piecesPerBox": 11.0,
        "totalPieces": 110.0,
        "weightPerBoxKg": 15.0,
        "totalWeightKg": 150.0,
        "sqftPerBox": 0.0,
        "totalSqft": 0.0,
        "sqmPerBox": 0.0,
        "totalSqm": 0.0
      }
    ]
  }
}
```

## 5. raise_inquiries - enquiry for many items (qty = boxes)

Request
```
POST https://pacific-inc.storenxt.in/api/method/dms_erp.sales.dealer_portal_api.raise_inquiries
Authorization: token <API_KEY>:<API_SECRET>
Content-Type: application/json

{
  "items": [
    {
      "item": "300X300 MYT Moroccan MR-165 (11Pcs Pkg)",
      "qty": 10
    }
  ]
}
```

Response (200)
```json
{
  "message": {
    "requestGroup": "INQ-2026-00032",
    "enquiry": "INQ-2026-00032",
    "items": [
      {
        "lineId": "7tst4djd8v",
        "productId": "300X300 MYT Moroccan MR-165 (11Pcs Pkg)",
        "requestedStyle": null,
        "qty": 10.0,
        "enteredQty": null,
        "enteredUom": null,
        "enteredBoxes": null,
        "damagedStock": false,
        "preferredBatchNo": null,
        "available": false,
        "availabilityStatus": "Out of Stock",
        "piecesPerBox": 11.0,
        "totalPieces": 110.0,
        "weightPerBoxKg": 15.0,
        "totalWeightKg": 150.0,
        "sqftPerBox": 0.0,
        "totalSqft": 0.0,
        "sqmPerBox": 0.0,
        "totalSqm": 0.0
      }
    ]
  }
}
```

## 6. list_my_enquiries

Request
```
GET https://pacific-inc.storenxt.in/api/method/dms_erp.sales.dealer_portal_api.list_my_enquiries?limit=1
Authorization: token <API_KEY>:<API_SECRET>
```

Response (200)
```json
{
  "message": {
    "items": [
      {
        "id": "INQ-2026-00031",
        "number": "INQ-2026-00031",
        "date": "2026-12-15",
        "createdAt": "2026-12-15 15:22:20.014817",
        "status": "Open",
        "itemCount": 1,
        "expectedDelivery": null,
        "customerPo": null,
        "items": [
          {
            "lineId": "2i9nc6f5lq",
            "productId": "BCP Bej EXP-12-039 - 300x300 -7.50MM-Ceramic Glazed Tiles - 09Pcs",
            "productName": "BCP Bej EXP-12-039 - 300x300 -7.50MM-Ceramic Glazed Tiles - 09Pcs",
            "requestedStyle": null,
            "qty": 40.0,
            "enteredQty": null,
            "enteredUom": null,
            "enteredBoxes": null,
            "damagedStock": false,
            "preferredBatchNo": null,
            "available": false,
            "availabilityStatus": "Out of Stock",
            "piecesPerBox": 9.0,
            "totalPieces": 360.0,
            "weightPerBoxKg": null,
            "totalWeightKg": null,
            "sqftPerBox": 0.0,
            "totalSqft": 0.0,
            "sqmPerBox": 0.0,
            "totalSqm": 0.0,
            "images": []
          }
        ]
      }
    ],
    "total": 28,
    "limit": 1,
    "offset": 0
  }
}
```

## 7. get_my_enquiry

Request
```
GET https://pacific-inc.storenxt.in/api/method/dms_erp.sales.dealer_portal_api.get_my_enquiry?enquiry=INQ-2026-00031
Authorization: token <API_KEY>:<API_SECRET>
```

Response (200)
```json
{
  "message": {
    "id": "INQ-2026-00031",
    "number": "INQ-2026-00031",
    "date": "2026-12-15",
    "createdAt": "2026-12-15 15:22:20.014817",
    "status": "Open",
    "itemCount": 1,
    "expectedDelivery": null,
    "customerPo": null,
    "items": [
      {
        "lineId": "2i9nc6f5lq",
        "productId": "BCP Bej EXP-12-039 - 300x300 -7.50MM-Ceramic Glazed Tiles - 09Pcs",
        "productName": "BCP Bej EXP-12-039 - 300x300 -7.50MM-Ceramic Glazed Tiles - 09Pcs",
        "requestedStyle": null,
        "qty": 40.0,
        "enteredQty": null,
        "enteredUom": null,
        "enteredBoxes": null,
        "damagedStock": false,
        "preferredBatchNo": null,
        "available": false,
        "availabilityStatus": "Out of Stock",
        "piecesPerBox": 9.0,
        "totalPieces": 360.0,
        "weightPerBoxKg": null,
        "totalWeightKg": null,
        "sqftPerBox": 0.0,
        "totalSqft": 0.0,
        "sqmPerBox": 0.0,
        "totalSqm": 0.0,
        "images": []
      }
    ]
  }
}
```

No price or stock count is returned. `inStock` says whether there is stock, `inTransitQty` / `inTransitEta` (and `inTransit` in check_availability) say what is arriving and when; empty means nothing is on order.

## Errors

| Status | Meaning |
|---|---|
| 401 | Wrong key or secret |
| 403 | API not allowed for this key, or an item that is not valid |
| 417 | A value is wrong; the message says why |
